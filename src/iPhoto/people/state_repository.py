"""SQLite state repository for persisted People user state."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Iterable, Literal

from iPhoto.recognition.restore_snapshot import has_saved_snapshot, open_context_read

import numpy as np

from iPhoto.domain.recognition_edits import IdentityRef
from iPhoto.sqlite_utils import configure_sqlite_connection, connect_sqlite
from iPhoto.recognition.promotion import (
    PROMOTION_CONFIRMED,
    PROMOTION_LEGACY_VISIBLE,
    IdentityPromotionRecord,
    automatic_promotion_state,
    merged_promotion_state,
    normalize_promotion_state,
)

from .records import (
    FaceRecord,
    IdentityGroupMember,
    ManualFaceRecord,
    PeopleGroupRecord,
    PersonProfile,
    PersonRecord,
)
from .repository_utils import (
    _deserialize_embedding,
    _group_id_for_member_key,
    _group_member_key,
    _normalize_name,
    _serialize_embedding,
    _unique_group_members,
    _unique_person_ids,
    _utc_now_iso,
    profile_state_for_sample_count,
)

_PEOPLE_PROMOTION_MIN_ASSETS = 3


def _reorder_subset(current: tuple[str, ...], requested: tuple[str, ...]) -> tuple[str, ...]:
    """Replace the requested slots while retaining entries absent from the view."""

    requested_keys = set(requested)
    replacements = iter(requested)
    order = [next(replacements) if key in requested_keys else key for key in current]
    order.extend(replacements)
    return tuple(order)


def _with_legacy_person_slots(order: tuple[str, ...], person_order: tuple[str, ...]) -> tuple[str, ...]:
    """Insert missing People ranks before the next ranked person or at the end."""

    if not order or not person_order:
        return order

    ranked = set(order)
    insert_before: dict[str, list[str]] = {}
    pending: list[str] = []
    for person_id in person_order:
        key = f"person:{person_id}"
        if key not in ranked:
            pending.append(key)
        elif pending:
            insert_before[key] = pending
            pending = []

    if not insert_before and not pending:
        return order

    merged = []
    for key in order:
        merged.extend(insert_before.get(key, ()))
        merged.append(key)
    merged.extend(pending)
    return tuple(merged)


@dataclass(frozen=True)
class PersonCoverRecord:
    person_id: str
    face_id: str | None
    face_key: str | None
    asset_id: str | None
    thumbnail_path: str | None
    is_custom: bool


@dataclass(frozen=True)
class IdentityRedirectRecord:
    source_kind: str
    source_id: str
    target_kind: str
    target_id: str
    updated_at: str


class IdentityMergeEnsureStatus(StrEnum):
    APPLIED = "applied"
    ALREADY_APPLIED = "already_applied"
    CONFLICT = "conflict"


@dataclass(frozen=True)
class IdentityMergeEnsureResult:
    status: IdentityMergeEnsureStatus
    group_redirects: dict[str, str | None]

    @property
    def succeeded(self) -> bool:
        return self.status in {
            IdentityMergeEnsureStatus.APPLIED,
            IdentityMergeEnsureStatus.ALREADY_APPLIED,
        }


class FaceStateRepository:
    def __init__(self, db_path: Path) -> None:
        self._db_path = Path(db_path)
        self._initialized = False
        self._initialize_lock = threading.Lock()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def initialize(self) -> None:
        if self._initialized:
            return
        with self._initialize_lock:
            if self._initialized:
                return
            self._db_path.parent.mkdir(parents=True, exist_ok=True)
            with closing(self._connect()) as conn:
                self._create_schema(conn)
                conn.commit()
            self._initialized = True

    def get_profiles(self) -> list[PersonProfile]:
        self.initialize()
        with closing(self._connect()) as conn:
            inferred_sample_counts = {
                str(row["person_id"]): int(row["sample_count"] or 0)
                for row in conn.execute(
                    """
                    SELECT person_id, COUNT(*) AS sample_count
                    FROM face_keys
                    GROUP BY person_id
                    """
                ).fetchall()
            }
            rows = conn.execute("""
                SELECT
                    person_id,
                    name,
                    center_embedding,
                    embedding_dim,
                    created_at,
                    updated_at,
                    sample_count,
                    profile_state
                FROM person_profiles
                """).fetchall()
            promotion_rows = conn.execute(
                "SELECT person_id, evidence_asset_count, promotion_state "
                "FROM person_identity_promotions"
            ).fetchall()
        promotions = {
            str(row["person_id"]): IdentityPromotionRecord(
                identity_id=str(row["person_id"]),
                evidence_asset_count=int(row["evidence_asset_count"] or 0),
                promotion_state=normalize_promotion_state(row["promotion_state"]),
            )
            for row in promotion_rows
        }
        profiles: list[PersonProfile] = []
        for row in rows:
            person_id = str(row["person_id"])
            sample_count = int(row["sample_count"] or 0)
            if sample_count <= 0:
                sample_count = inferred_sample_counts.get(person_id, 0)
            promotion = promotions.get(person_id)
            evidence_asset_count = (
                promotion.evidence_asset_count if promotion is not None else sample_count
            )
            profiles.append(
                PersonProfile(
                    person_id=person_id,
                    name=row["name"],
                    center_embedding=_deserialize_embedding(
                        row["center_embedding"],
                        int(row["embedding_dim"]),
                    ),
                    embedding_dim=int(row["embedding_dim"]),
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                    sample_count=sample_count,
                    profile_state=profile_state_for_sample_count(evidence_asset_count),
                    evidence_asset_count=evidence_asset_count,
                    promotion_state=(
                        promotion.promotion_state
                        if promotion is not None
                        else PROMOTION_LEGACY_VISIBLE
                    ),
                )
            )
        return profiles

    def get_profile(self, person_id: str) -> PersonProfile | None:
        """Return the profile for a single person, or None if not found."""
        if not person_id:
            return None
        self.initialize()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    person_id,
                    name,
                    center_embedding,
                    embedding_dim,
                    created_at,
                    updated_at,
                    sample_count,
                    profile_state
                FROM person_profiles
                WHERE person_id = ?
                """,
                (person_id,),
            ).fetchone()
            if row is None:
                return None
            sample_count = int(row["sample_count"] or 0)
            if sample_count <= 0:
                inferred_row = conn.execute(
                    """
                    SELECT COUNT(*) AS sample_count
                    FROM face_keys
                    WHERE person_id = ?
                    """,
                    (person_id,),
                ).fetchone()
                if inferred_row is not None:
                    sample_count = int(inferred_row["sample_count"] or 0)
            promotion_row = conn.execute(
                "SELECT evidence_asset_count, promotion_state "
                "FROM person_identity_promotions WHERE person_id = ?",
                (person_id,),
            ).fetchone()
        evidence_asset_count = (
            int(promotion_row["evidence_asset_count"] or 0)
            if promotion_row is not None
            else sample_count
        )
        return PersonProfile(
            person_id=str(row["person_id"]),
            name=row["name"],
            center_embedding=_deserialize_embedding(
                row["center_embedding"],
                int(row["embedding_dim"]),
            ),
            embedding_dim=int(row["embedding_dim"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            sample_count=sample_count,
            profile_state=profile_state_for_sample_count(evidence_asset_count),
            evidence_asset_count=evidence_asset_count,
            promotion_state=(
                normalize_promotion_state(promotion_row["promotion_state"])
                if promotion_row is not None
                else PROMOTION_LEGACY_VISIBLE
            ),
        )

    def get_promotion_records(
        self,
        person_ids: Iterable[str] = (),
    ) -> dict[str, IdentityPromotionRecord]:
        self.initialize()
        ids = tuple(dict.fromkeys(str(value) for value in person_ids if value))
        with closing(self._connect()) as conn:
            if ids:
                rows: list[sqlite3.Row] = []
                for start in range(0, len(ids), 500):
                    chunk = ids[start : start + 500]
                    placeholders = ", ".join("?" for _ in chunk)
                    rows.extend(
                        conn.execute(
                            "SELECT person_id, evidence_asset_count, promotion_state "
                            f"FROM person_identity_promotions WHERE person_id IN ({placeholders})",
                            chunk,
                        ).fetchall()
                    )
            else:
                rows = conn.execute(
                    "SELECT person_id, evidence_asset_count, promotion_state "
                    "FROM person_identity_promotions"
                ).fetchall()
        return {
            str(row["person_id"]): IdentityPromotionRecord(
                identity_id=str(row["person_id"]),
                evidence_asset_count=int(row["evidence_asset_count"] or 0),
                promotion_state=normalize_promotion_state(row["promotion_state"]),
            )
            for row in rows
        }

    def confirm_person(self, person_id: str) -> None:
        if not person_id:
            return
        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO person_identity_promotions (
                    person_id, evidence_asset_count, promotion_state, updated_at
                ) VALUES (?, 0, ?, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    promotion_state = excluded.promotion_state,
                    updated_at = excluded.updated_at
                """,
                (person_id, PROMOTION_CONFIRMED, _utc_now_iso()),
            )
            conn.commit()

    def get_manual_faces(self) -> list[ManualFaceRecord]:
        self.initialize()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT
                    face_id, asset_id, asset_rel, box_x, box_y, box_w, box_h,
                    thumbnail_path, person_id, created_at, image_width, image_height
                FROM manual_faces
                ORDER BY created_at ASC, face_id ASC
                """
            ).fetchall()
        return [self._manual_face_from_row(row) for row in rows]

    def get_manual_face(self, face_id: str) -> ManualFaceRecord | None:
        if not face_id:
            return None
        self.initialize()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT
                    face_id, asset_id, asset_rel, box_x, box_y, box_w, box_h,
                    thumbnail_path, person_id, created_at, image_width, image_height
                FROM manual_faces
                WHERE face_id = ?
                """,
                (face_id,),
            ).fetchone()
        return self._manual_face_from_row(row) if row is not None else None

    def get_manual_faces_for_asset(self, asset_id: str) -> list[ManualFaceRecord]:
        if not asset_id:
            return []
        self.initialize()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT
                    face_id, asset_id, asset_rel, box_x, box_y, box_w, box_h,
                    thumbnail_path, person_id, created_at, image_width, image_height
                FROM manual_faces
                WHERE asset_id = ?
                ORDER BY box_x ASC, box_y ASC, face_id ASC
                """,
                (asset_id,),
            ).fetchall()
        return [self._manual_face_from_row(row) for row in rows]

    def get_manual_faces_for_persons(
        self,
        person_ids: Iterable[str],
    ) -> list[ManualFaceRecord]:
        return self._get_manual_faces_by("person_id", _unique_person_ids(person_ids))

    def get_manual_faces_by_ids(self, face_ids: Iterable[str]) -> list[ManualFaceRecord]:
        unique_ids = tuple(dict.fromkeys(str(face_id) for face_id in face_ids if face_id))
        return self._get_manual_faces_by("face_id", unique_ids)

    def _get_manual_faces_by(
        self, column: Literal["person_id", "face_id"], unique_ids: tuple[str, ...]
    ) -> list[ManualFaceRecord]:
        if not unique_ids:
            return []
        self.initialize()
        rows: list[sqlite3.Row] = []
        with closing(self._connect()) as conn:
            for start in range(0, len(unique_ids), 900):
                chunk = unique_ids[start : start + 900]
                placeholders = ", ".join("?" for _ in chunk)
                rows.extend(
                    conn.execute(
                        f"""
                        SELECT
                            face_id, asset_id, asset_rel, box_x, box_y, box_w, box_h,
                            thumbnail_path, person_id, created_at, image_width, image_height
                        FROM manual_faces
                        WHERE {column} IN ({placeholders})
                        """,
                        chunk,
                    ).fetchall()
                )
        faces = [self._manual_face_from_row(row) for row in rows]
        return sorted(faces, key=lambda face: (face.created_at, face.face_id))

    def get_manual_person_ids_for_asset_ids(self, asset_ids: Iterable[str]) -> set[str]:
        unique_ids = [str(asset_id) for asset_id in dict.fromkeys(asset_ids) if asset_id]
        if not unique_ids:
            return set()
        self.initialize()
        chunk_size = 900
        person_ids: set[str] = set()
        with closing(self._connect()) as conn:
            for start in range(0, len(unique_ids), chunk_size):
                chunk = unique_ids[start : start + chunk_size]
                placeholders = ", ".join(["?"] * len(chunk))
                rows = conn.execute(
                    f"""
                    SELECT DISTINCT person_id
                    FROM manual_faces
                    WHERE asset_id IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()
                person_ids.update(str(row["person_id"]) for row in rows if row["person_id"])
        return person_ids

    def get_profile_name_map(self, person_ids: Iterable[str]) -> dict[str, str | None]:
        unique_ids = _unique_person_ids(person_ids)
        if not unique_ids:
            return {}
        self.initialize()
        placeholders = ", ".join(["?"] * len(unique_ids))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT person_id, name
                FROM person_profiles
                WHERE person_id IN ({placeholders})
                """,
                unique_ids,
            ).fetchall()
        return {str(row["person_id"]): row["name"] for row in rows if row["person_id"]}

    def upsert_manual_face(self, face: ManualFaceRecord) -> None:
        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO manual_faces (
                    face_id, asset_id, asset_rel, box_x, box_y, box_w, box_h,
                    thumbnail_path, person_id, created_at, image_width, image_height
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(face_id) DO UPDATE SET
                    asset_id = excluded.asset_id,
                    asset_rel = excluded.asset_rel,
                    box_x = excluded.box_x,
                    box_y = excluded.box_y,
                    box_w = excluded.box_w,
                    box_h = excluded.box_h,
                    thumbnail_path = excluded.thumbnail_path,
                    person_id = excluded.person_id,
                    created_at = excluded.created_at,
                    image_width = excluded.image_width,
                    image_height = excluded.image_height
                """,
                (
                    face.face_id,
                    face.asset_id,
                    face.asset_rel,
                    face.box_x,
                    face.box_y,
                    face.box_w,
                    face.box_h,
                    face.thumbnail_path,
                    face.person_id,
                    face.created_at,
                    face.image_width,
                    face.image_height,
                ),
            )
            conn.commit()

    def add_manual_face(
        self,
        face: ManualFaceRecord,
        *,
        person_name: str | None = None,
    ) -> None:
        self.initialize()
        timestamp = _utc_now_iso()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO manual_faces (
                    face_id, asset_id, asset_rel, box_x, box_y, box_w, box_h,
                    thumbnail_path, person_id, created_at, image_width, image_height
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(face_id) DO UPDATE SET
                    asset_id = excluded.asset_id,
                    asset_rel = excluded.asset_rel,
                    box_x = excluded.box_x,
                    box_y = excluded.box_y,
                    box_w = excluded.box_w,
                    box_h = excluded.box_h,
                    thumbnail_path = excluded.thumbnail_path,
                    person_id = excluded.person_id,
                    created_at = excluded.created_at,
                    image_width = excluded.image_width,
                    image_height = excluded.image_height
                """,
                (
                    face.face_id,
                    face.asset_id,
                    face.asset_rel,
                    face.box_x,
                    face.box_y,
                    face.box_w,
                    face.box_h,
                    face.thumbnail_path,
                    face.person_id,
                    face.created_at,
                    face.image_width,
                    face.image_height,
                ),
            )
            if person_name is not None:
                conn.execute(
                    """
                    INSERT INTO person_profiles (
                        person_id, name, center_embedding, embedding_dim,
                        created_at, updated_at, sample_count, profile_state
                    ) VALUES (?, ?, ?, 0, ?, ?, 0, 'unstable')
                    ON CONFLICT(person_id) DO UPDATE SET
                        name = COALESCE(excluded.name, person_profiles.name),
                        updated_at = excluded.updated_at
                    """,
                    (
                        face.person_id,
                        _normalize_name(person_name),
                        sqlite3.Binary(b""),
                        face.created_at,
                        timestamp,
                    ),
                )
            conn.execute(
                """
                INSERT INTO person_covers (
                    person_id, face_id, face_key, asset_id, thumbnail_path, is_custom, updated_at
                ) VALUES (?, ?, NULL, ?, ?, 1, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    face_id = excluded.face_id,
                    face_key = excluded.face_key,
                    asset_id = excluded.asset_id,
                    thumbnail_path = excluded.thumbnail_path,
                    is_custom = 1,
                    updated_at = excluded.updated_at
                """,
                (
                    face.person_id,
                    face.face_id,
                    face.asset_id,
                    face.thumbnail_path,
                    timestamp,
                ),
            )
            row = conn.execute(
                "SELECT sort_order FROM person_card_orders WHERE person_id = ?",
                (face.person_id,),
            ).fetchone()
            if row is None:
                max_order = conn.execute(
                    "SELECT MAX(sort_order) AS max_order FROM person_card_orders"
                ).fetchone()
                next_order = int(max_order["max_order"]) + 1 if max_order and max_order["max_order"] is not None else 0
                conn.execute(
                    """
                    INSERT INTO person_card_orders (person_id, sort_order, updated_at)
                    VALUES (?, ?, ?)
                    """,
                    (face.person_id, next_order, timestamp),
                )
            conn.execute(
                """
                INSERT INTO person_identity_promotions (
                    person_id, evidence_asset_count, promotion_state, updated_at
                ) VALUES (?, 1, ?, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    promotion_state = excluded.promotion_state,
                    updated_at = excluded.updated_at
                """,
                (face.person_id, PROMOTION_CONFIRMED, timestamp),
            )
            conn.commit()

    def delete_manual_face(self, face_id: str) -> None:
        if not face_id:
            return
        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM manual_faces WHERE face_id = ?", (face_id,))
            conn.commit()

    def move_manual_face(self, face_id: str, target_person_id: str) -> bool:
        if not face_id or not target_person_id:
            return False
        self.initialize()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM manual_faces WHERE face_id = ?",
                (face_id,),
            ).fetchone()
            if row is None:
                return False
            conn.execute(
                "UPDATE manual_faces SET person_id = ? WHERE face_id = ?",
                (target_person_id, face_id),
            )
            conn.execute(
                """
                INSERT INTO person_identity_promotions (
                    person_id, evidence_asset_count, promotion_state, updated_at
                ) VALUES (?, 0, ?, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    promotion_state = excluded.promotion_state,
                    updated_at = excluded.updated_at
                """,
                (target_person_id, PROMOTION_CONFIRMED, _utc_now_iso()),
            )
            conn.commit()
        return True

    def get_person_order_map(self, person_ids: Iterable[str]) -> dict[str, int]:
        unique_ids = _unique_person_ids(person_ids)
        if not unique_ids:
            return {}

        self.initialize()
        placeholders = ", ".join(["?"] * len(unique_ids))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT person_id, sort_order
                FROM person_card_orders
                WHERE person_id IN ({placeholders})
                """,
                unique_ids,
            ).fetchall()
        return {
            str(row["person_id"]): int(row["sort_order"])
            for row in rows
            if row["person_id"] is not None and row["sort_order"] is not None
        }

    def set_person_order(self, person_ids: Iterable[str]) -> None:
        ordered_ids = _unique_person_ids(person_ids)
        self.initialize()
        with closing(self._connect()) as conn:
            self._write_person_order(conn, ordered_ids)
            if ordered_ids:
                placeholders = ", ".join(["?"] * len(ordered_ids))
                conn.execute(
                    f"DELETE FROM person_card_orders WHERE person_id NOT IN ({placeholders})",
                    ordered_ids,
                )
                dashboard_order = self._read_identity_card_order(conn)
                if dashboard_order:
                    self._write_identity_card_order(
                        conn,
                        _reorder_subset(
                            dashboard_order, tuple(f"person:{value}" for value in ordered_ids)
                        ),
                    )
            else:
                conn.execute("DELETE FROM person_card_orders")
                conn.execute("DELETE FROM identity_card_orders WHERE identity_key LIKE 'person:%'")
            conn.commit()

    @staticmethod
    def _write_person_order(conn: sqlite3.Connection, person_ids: tuple[str, ...]) -> None:
        updated_at = _utc_now_iso()
        conn.executemany(
            """
            INSERT INTO person_card_orders (person_id, sort_order, updated_at)
            VALUES (?, ?, ?)
            ON CONFLICT(person_id) DO UPDATE SET
                sort_order = excluded.sort_order,
                updated_at = excluded.updated_at
            """,
            [(person_id, index, updated_at) for index, person_id in enumerate(person_ids)],
        )

    def get_identity_card_order(self) -> tuple[str, ...]:
        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN")
            order = self._read_identity_card_order(conn)
            if not order:
                return order
            return _with_legacy_person_slots(order, self._read_legacy_person_order(conn))

    def set_identity_card_order(self, identity_keys: Iterable[str]) -> tuple[str, ...]:
        identities = tuple(dict.fromkeys(
            identity for key in identity_keys if (identity := IdentityRef.parse(key)) is not None
        ))
        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute("BEGIN IMMEDIATE")
            person_order = self._read_legacy_person_order(conn)
            person_ids = tuple(identity.entity_id for identity in identities if identity.kind == "person")
            next_person_order = _reorder_subset(person_order, person_ids)
            order = _reorder_subset(
                self._read_identity_card_order(conn), tuple(identity.key for identity in identities)
            )
            order = _with_legacy_person_slots(order, next_person_order)
            self._write_identity_card_order(conn, order)
            if next_person_order != person_order:
                self._write_person_order(conn, next_person_order)
            conn.commit()
        return order

    @staticmethod
    def _read_legacy_person_order(conn: sqlite3.Connection) -> tuple[str, ...]:
        return tuple(
            row["person_id"]
            for row in conn.execute(
                """
                SELECT orders.person_id
                FROM person_card_orders AS orders
                WHERE NOT EXISTS (
                    SELECT 1 FROM identity_redirects
                    WHERE source_kind = 'person' AND source_id = orders.person_id
                )
                ORDER BY orders.sort_order, orders.person_id
                """
            )
        )

    @staticmethod
    def _read_identity_card_order(conn: sqlite3.Connection) -> tuple[str, ...]:
        return tuple(row["identity_key"] for row in conn.execute(
            "SELECT identity_key FROM identity_card_orders ORDER BY sort_order, identity_key"
        ))

    @staticmethod
    def _write_identity_card_order(conn: sqlite3.Connection, order: tuple[str, ...]) -> None:
        conn.executemany(
            """
            INSERT INTO identity_card_orders (identity_key, sort_order) VALUES (?, ?)
            ON CONFLICT(identity_key) DO UPDATE SET sort_order = excluded.sort_order
            """,
            [(key, index) for index, key in enumerate(order)],
        )

    @staticmethod
    def _remap_identity_card_order(
        conn: sqlite3.Connection, source_key: str, target_key: str
    ) -> None:
        # A ranked target keeps its own position; an unranked target inherits the source position.
        conn.execute(
            "UPDATE OR IGNORE identity_card_orders SET identity_key = ? WHERE identity_key = ?",
            (target_key, source_key),
        )
        conn.execute("DELETE FROM identity_card_orders WHERE identity_key = ?", (source_key,))

    def set_group_order(self, group_ids: Iterable[str]) -> None:
        ordered_ids = [str(group_id) for group_id in dict.fromkeys(group_ids) if group_id]
        self.initialize()
        updated_at = _utc_now_iso()
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT INTO group_card_orders (group_id, sort_order, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    sort_order = excluded.sort_order,
                    updated_at = excluded.updated_at
                """,
                [
                    (group_id, index, updated_at)
                    for index, group_id in enumerate(ordered_ids)
                ],
            )
            if ordered_ids:
                placeholders = ", ".join(["?"] * len(ordered_ids))
                conn.execute(
                    f"DELETE FROM group_card_orders WHERE group_id NOT IN ({placeholders})",
                    ordered_ids,
                )
            else:
                conn.execute("DELETE FROM group_card_orders")
            conn.commit()

    def get_person_hidden_map(self, person_ids: Iterable[str]) -> dict[str, bool]:
        unique_ids = _unique_person_ids(person_ids)
        if not unique_ids:
            return {}

        self.initialize()
        placeholders = ", ".join(["?"] * len(unique_ids))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT person_id
                FROM hidden_people
                WHERE person_id IN ({placeholders})
                """,
                unique_ids,
            ).fetchall()
        return {str(row["person_id"]): True for row in rows if row["person_id"] is not None}

    def is_person_hidden(self, person_id: str) -> bool:
        if not person_id:
            return False
        self.initialize()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM hidden_people WHERE person_id = ?",
                (person_id,),
            ).fetchone()
        return row is not None

    def set_person_hidden(self, person_id: str, hidden: bool) -> None:
        if not person_id:
            return
        self.initialize()
        updated_at = _utc_now_iso()
        with closing(self._connect()) as conn:
            if hidden:
                conn.execute(
                    """
                    INSERT INTO hidden_people (person_id, updated_at)
                    VALUES (?, ?)
                    ON CONFLICT(person_id) DO UPDATE SET
                        updated_at = excluded.updated_at
                    """,
                    (person_id, updated_at),
                )
            else:
                conn.execute("DELETE FROM hidden_people WHERE person_id = ?", (person_id,))
            conn.commit()

    def get_face_key_map(self, face_keys: Iterable[str]) -> dict[str, str]:
        unique_face_keys = [face_key for face_key in dict.fromkeys(face_keys) if face_key]
        if not unique_face_keys:
            return {}

        self.initialize()
        placeholders = ", ".join(["?"] * len(unique_face_keys))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT face_key, person_id
                FROM face_keys
                WHERE face_key IN ({placeholders})
                """,
                unique_face_keys,
            ).fetchall()
        return {row["face_key"]: row["person_id"] for row in rows}

    def get_rejected_face_keys(self, face_keys: Iterable[str]) -> set[str]:
        unique_face_keys = [face_key for face_key in dict.fromkeys(face_keys) if face_key]
        if not unique_face_keys:
            return set()

        self.initialize()
        chunk_size = 900
        rejected: set[str] = set()
        with closing(self._connect()) as conn:
            for start in range(0, len(unique_face_keys), chunk_size):
                chunk = unique_face_keys[start : start + chunk_size]
                placeholders = ", ".join(["?"] * len(chunk))
                rows = conn.execute(
                    f"""
                    SELECT face_key
                    FROM rejected_face_keys
                    WHERE face_key IN ({placeholders})
                    """,
                    chunk,
                ).fetchall()
                rejected.update(str(row["face_key"]) for row in rows if row["face_key"])
        return rejected

    def reject_face_key(self, face_key: str, *, asset_id: str, asset_rel: str) -> None:
        if not face_key:
            return

        self.initialize()
        updated_at = _utc_now_iso()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO rejected_face_keys (
                    face_key, asset_id, asset_rel, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(face_key) DO UPDATE SET
                    asset_id = excluded.asset_id,
                    asset_rel = excluded.asset_rel,
                    updated_at = excluded.updated_at
                """,
                (face_key, asset_id, asset_rel, updated_at),
            )
            conn.execute("DELETE FROM face_keys WHERE face_key = ?", (face_key,))
            conn.commit()

    def assign_face_key(
        self,
        face_key: str,
        person_id: str,
        *,
        asset_id: str,
        asset_rel: str,
    ) -> None:
        if not face_key or not person_id:
            return

        self.initialize()
        updated_at = _utc_now_iso()
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM rejected_face_keys WHERE face_key = ?", (face_key,))
            conn.execute(
                """
                INSERT INTO face_keys (
                    face_key, person_id, asset_id, asset_rel, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(face_key) DO UPDATE SET
                    person_id = excluded.person_id,
                    asset_id = excluded.asset_id,
                    asset_rel = excluded.asset_rel,
                    updated_at = excluded.updated_at
                """,
                (face_key, person_id, asset_id, asset_rel, updated_at),
            )
            conn.commit()

    def sync_scan_results(self, persons: list[PersonRecord], faces: list[FaceRecord]) -> None:
        self.initialize()
        evidence_assets_by_person: dict[str, set[str]] = {}
        for face in faces:
            if face.person_id and face.asset_id:
                evidence_assets_by_person.setdefault(face.person_id, set()).add(face.asset_id)
        for face in self.get_manual_faces():
            if face.person_id and face.asset_id:
                evidence_assets_by_person.setdefault(face.person_id, set()).add(face.asset_id)
        person_rows = []
        for person in persons:
            sample_count = max(int(person.sample_count), int(person.face_count))
            evidence_asset_count = len(
                evidence_assets_by_person.get(person.person_id, set())
            )
            person_rows.append(
                (
                    person.person_id,
                    _normalize_name(person.name),
                    _serialize_embedding(person.center_embedding),
                    int(person.center_embedding.shape[0]),
                    person.created_at,
                    person.updated_at,
                    sample_count,
                    profile_state_for_sample_count(evidence_asset_count),
                )
            )
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT INTO person_profiles (
                    person_id, name, center_embedding, embedding_dim,
                    created_at, updated_at, sample_count, profile_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    name = COALESCE(excluded.name, person_profiles.name),
                    center_embedding = excluded.center_embedding,
                    embedding_dim = excluded.embedding_dim,
                    updated_at = excluded.updated_at,
                    sample_count = excluded.sample_count,
                    profile_state = excluded.profile_state
                """,
                person_rows,
            )
            timestamp = _utc_now_iso()
            for person in persons:
                evidence_asset_count = len(
                    evidence_assets_by_person.get(person.person_id, set())
                )
                state = automatic_promotion_state(
                    evidence_asset_count,
                    minimum_evidence=_PEOPLE_PROMOTION_MIN_ASSETS,
                )
                conn.execute(
                    """
                    INSERT INTO person_identity_promotions (
                        person_id, evidence_asset_count, promotion_state, updated_at
                    ) VALUES (?, ?, ?, ?)
                    ON CONFLICT(person_id) DO UPDATE SET
                        evidence_asset_count = excluded.evidence_asset_count,
                        promotion_state = CASE
                            WHEN person_identity_promotions.promotion_state IN (
                                'confirmed', 'legacy_visible'
                            ) THEN person_identity_promotions.promotion_state
                            ELSE excluded.promotion_state
                        END,
                        updated_at = excluded.updated_at
                    """,
                    (person.person_id, evidence_asset_count, state, timestamp),
                )
            conn.executemany(
                """
                INSERT INTO face_keys (
                    face_key, person_id, asset_id, asset_rel, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(face_key) DO UPDATE SET
                    person_id = excluded.person_id,
                    asset_id = excluded.asset_id,
                    asset_rel = excluded.asset_rel,
                    updated_at = excluded.updated_at
                """,
                [
                    (
                        face.face_key,
                        face.person_id,
                        face.asset_id,
                        face.asset_rel,
                        timestamp,
                    )
                    for face in faces
                    if face.face_key and face.person_id
                ],
            )
            manual_person_rows = conn.execute(
                """
                SELECT DISTINCT person_id
                FROM manual_faces
                """
            ).fetchall()
            ordered_ids = _unique_person_ids(
                [
                    *(person.person_id for person in persons if person.person_id),
                    *(str(row["person_id"]) for row in manual_person_rows if row["person_id"]),
                ]
            )
            if ordered_ids:
                placeholders = ", ".join(["?"] * len(ordered_ids))
                rows = conn.execute(
                    f"""
                    SELECT person_id, sort_order
                    FROM person_card_orders
                    WHERE person_id IN ({placeholders})
                    """,
                    ordered_ids,
                ).fetchall()
                existing_order = {
                    str(row["person_id"]): int(row["sort_order"])
                    for row in rows
                    if row["person_id"] is not None and row["sort_order"] is not None
                }
                next_ids = [person_id for person_id, _order in sorted(existing_order.items(), key=lambda item: item[1])]
                next_ids.extend(person_id for person_id in ordered_ids if person_id not in existing_order)
                conn.executemany(
                    """
                    INSERT INTO person_card_orders (person_id, sort_order, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(person_id) DO UPDATE SET
                        sort_order = excluded.sort_order,
                        updated_at = excluded.updated_at
                    """,
                    [
                        (person_id, index, timestamp)
                        for index, person_id in enumerate(next_ids)
                    ],
                )
                conn.execute(
                    f"DELETE FROM person_card_orders WHERE person_id NOT IN ({placeholders})",
                    ordered_ids,
                )
            else:
                conn.execute("DELETE FROM person_card_orders")
            conn.commit()

    def rename_person(self, person_id: str, name_or_none: str | None) -> None:
        self.initialize()
        updated_at = _utc_now_iso()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO person_profiles (
                    person_id, name, center_embedding, embedding_dim,
                    created_at, updated_at, sample_count, profile_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    name = excluded.name,
                    updated_at = excluded.updated_at
                """,
                (
                    person_id,
                    _normalize_name(name_or_none),
                    sqlite3.Binary(b""),
                    0,
                    updated_at,
                    updated_at,
                    0,
                    "unstable",
                ),
            )
            if _normalize_name(name_or_none) is not None:
                conn.execute(
                    """
                    INSERT INTO person_identity_promotions (
                        person_id, evidence_asset_count, promotion_state, updated_at
                    ) VALUES (?, 0, ?, ?)
                    ON CONFLICT(person_id) DO UPDATE SET
                        promotion_state = excluded.promotion_state,
                        updated_at = excluded.updated_at
                    """,
                    (person_id, PROMOTION_CONFIRMED, updated_at),
                )
            conn.commit()

    def upsert_person_profile(
        self,
        person_id: str,
        *,
        name_or_none: str | None,
        created_at: str | None = None,
        center_embedding: np.ndarray | None = None,
        sample_count: int = 0,
        evidence_asset_count: int | None = None,
    ) -> None:
        if not person_id:
            return

        self.initialize()
        timestamp = _utc_now_iso()
        normalized_name = _normalize_name(name_or_none)
        embedding = (
            center_embedding
            if center_embedding is not None
            else np.empty((0,), dtype=np.float32)
        )
        created_value = str(created_at or timestamp)
        profile_sample_count = max(int(sample_count), 0)
        profile_evidence_count = max(
            int(profile_sample_count if evidence_asset_count is None else evidence_asset_count),
            0,
        )
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO person_profiles (
                    person_id, name, center_embedding, embedding_dim,
                    created_at, updated_at, sample_count, profile_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    name = COALESCE(excluded.name, person_profiles.name),
                    center_embedding = excluded.center_embedding,
                    embedding_dim = excluded.embedding_dim,
                    updated_at = excluded.updated_at,
                    sample_count = excluded.sample_count,
                    profile_state = excluded.profile_state
                """,
                (
                    person_id,
                    normalized_name,
                    _serialize_embedding(embedding),
                    int(embedding.shape[0]),
                    created_value,
                    timestamp,
                    profile_sample_count,
                    profile_state_for_sample_count(profile_evidence_count),
                ),
            )
            state = automatic_promotion_state(
                profile_evidence_count,
                minimum_evidence=_PEOPLE_PROMOTION_MIN_ASSETS,
            )
            conn.execute(
                """
                INSERT INTO person_identity_promotions (
                    person_id, evidence_asset_count, promotion_state, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    evidence_asset_count = excluded.evidence_asset_count,
                    promotion_state = CASE
                        WHEN person_identity_promotions.promotion_state IN (
                            'confirmed', 'legacy_visible'
                        ) THEN person_identity_promotions.promotion_state
                        ELSE excluded.promotion_state
                    END,
                    updated_at = excluded.updated_at
                """,
                (person_id, profile_evidence_count, state, timestamp),
            )
            conn.commit()

    def merge_persons(
        self,
        source_person_id: str,
        target_person_id: str,
        *,
        center_embedding: np.ndarray,
        target_name: str | None,
        target_created_at: str,
        sample_count: int,
        evidence_asset_count: int,
        hidden_state: bool,
    ) -> dict[str, str | None]:
        self.initialize()
        updated_at = _utc_now_iso()
        group_redirects: dict[str, str | None] = {}
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO person_profiles (
                    person_id, name, center_embedding, embedding_dim,
                    created_at, updated_at, sample_count, profile_state
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    name = COALESCE(excluded.name, person_profiles.name),
                    center_embedding = excluded.center_embedding,
                    embedding_dim = excluded.embedding_dim,
                    updated_at = excluded.updated_at,
                    sample_count = excluded.sample_count,
                    profile_state = excluded.profile_state
                """,
                (
                    target_person_id,
                    _normalize_name(target_name),
                    _serialize_embedding(center_embedding),
                    int(center_embedding.shape[0]),
                    target_created_at,
                    updated_at,
                    int(sample_count),
                    profile_state_for_sample_count(evidence_asset_count),
                ),
            )
            promotion_rows = conn.execute(
                """
                SELECT person_id, promotion_state
                FROM person_identity_promotions
                WHERE person_id IN (?, ?)
                """,
                (source_person_id, target_person_id),
            ).fetchall()
            promotion_states = {
                str(row["person_id"]): str(row["promotion_state"])
                for row in promotion_rows
            }
            merged_state = merged_promotion_state(
                promotion_states.get(source_person_id),
                promotion_states.get(target_person_id),
                evidence_asset_count=evidence_asset_count,
                minimum_evidence=_PEOPLE_PROMOTION_MIN_ASSETS,
            )
            conn.execute(
                """
                INSERT INTO person_identity_promotions (
                    person_id, evidence_asset_count, promotion_state, updated_at
                ) VALUES (?, ?, ?, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    evidence_asset_count = excluded.evidence_asset_count,
                    promotion_state = excluded.promotion_state,
                    updated_at = excluded.updated_at
                """,
                (target_person_id, evidence_asset_count, merged_state, updated_at),
            )
            conn.execute(
                "DELETE FROM person_identity_promotions WHERE person_id = ?",
                (source_person_id,),
            )
            conn.execute(
                "UPDATE face_keys SET person_id = ?, updated_at = ? WHERE person_id = ?",
                (target_person_id, updated_at, source_person_id),
            )
            self._remap_identity_redirect_targets(
                conn,
                target_kind="person",
                source_target_id=source_person_id,
                target_target_id=target_person_id,
                updated_at=updated_at,
            )
            conn.execute(
                "UPDATE manual_faces SET person_id = ? WHERE person_id = ?",
                (target_person_id, source_person_id),
            )
            source_cover = conn.execute(
                """
                SELECT face_id, face_key, asset_id, thumbnail_path, is_custom
                FROM person_covers
                WHERE person_id = ?
                """,
                (source_person_id,),
            ).fetchone()
            target_cover = conn.execute(
                """
                SELECT is_custom
                FROM person_covers
                WHERE person_id = ?
                """,
                (target_person_id,),
            ).fetchone()
            if (
                source_cover is not None
                and int(source_cover["is_custom"]) == 1
                and (target_cover is None or int(target_cover["is_custom"]) == 0)
            ):
                conn.execute(
                    """
                    INSERT INTO person_covers (
                        person_id, face_id, face_key, asset_id, thumbnail_path, is_custom, updated_at
                    ) VALUES (?, ?, ?, ?, ?, 1, ?)
                    ON CONFLICT(person_id) DO UPDATE SET
                        face_id = excluded.face_id,
                        face_key = excluded.face_key,
                        asset_id = excluded.asset_id,
                        thumbnail_path = excluded.thumbnail_path,
                        is_custom = 1,
                        updated_at = excluded.updated_at
                    """,
                    (
                        target_person_id,
                        source_cover["face_id"],
                        source_cover["face_key"],
                        source_cover["asset_id"],
                        source_cover["thumbnail_path"],
                        updated_at,
                    ),
                )
            conn.execute("DELETE FROM person_covers WHERE person_id = ?", (source_person_id,))
            source_order = conn.execute(
                """
                SELECT sort_order
                FROM person_card_orders
                WHERE person_id = ?
                """,
                (source_person_id,),
            ).fetchone()
            target_order = conn.execute(
                """
                SELECT sort_order
                FROM person_card_orders
                WHERE person_id = ?
                """,
                (target_person_id,),
            ).fetchone()
            merged_order = None
            if target_order is not None:
                merged_order = int(target_order["sort_order"])
            elif source_order is not None:
                merged_order = int(source_order["sort_order"])
            if merged_order is not None:
                conn.execute(
                    """
                    INSERT INTO person_card_orders (person_id, sort_order, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(person_id) DO UPDATE SET
                        sort_order = excluded.sort_order,
                        updated_at = excluded.updated_at
                    """,
                    (target_person_id, merged_order, updated_at),
                )
            conn.execute("DELETE FROM person_card_orders WHERE person_id = ?", (source_person_id,))
            self._remap_identity_card_order(
                conn, f"person:{source_person_id}", f"person:{target_person_id}"
            )
            if hidden_state:
                conn.execute(
                    """
                    INSERT INTO hidden_people (person_id, updated_at)
                    VALUES (?, ?)
                    ON CONFLICT(person_id) DO UPDATE SET
                        updated_at = excluded.updated_at
                    """,
                    (target_person_id, updated_at),
                )
            else:
                conn.execute("DELETE FROM hidden_people WHERE person_id = ?", (target_person_id,))
            conn.execute("DELETE FROM hidden_people WHERE person_id = ?", (source_person_id,))
            conn.execute("DELETE FROM person_profiles WHERE person_id = ?", (source_person_id,))
            group_redirects = self._remap_groups_for_merged_person(
                conn,
                source_person_id=source_person_id,
                target_person_id=target_person_id,
                updated_at=updated_at,
            )
            conn.commit()
        return group_redirects

    def get_person_cover_thumbnail_map(self, person_ids: Iterable[str]) -> dict[str, str]:
        return {
            person_id: cover.thumbnail_path
            for person_id, cover in self.get_person_covers(person_ids).items()
            if cover.thumbnail_path
        }

    def get_person_covers(self, person_ids: Iterable[str]) -> dict[str, PersonCoverRecord]:
        unique_ids = _unique_person_ids(person_ids)
        if not unique_ids:
            return {}

        self.initialize()
        placeholders = ", ".join(["?"] * len(unique_ids))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT person_id, face_id, face_key, asset_id, thumbnail_path, is_custom
                FROM person_covers
                WHERE person_id IN ({placeholders})
                """,
                unique_ids,
            ).fetchall()
        return {
            str(row["person_id"]): PersonCoverRecord(
                person_id=str(row["person_id"]),
                face_id=str(row["face_id"]) if row["face_id"] else None,
                face_key=str(row["face_key"]) if row["face_key"] else None,
                asset_id=str(row["asset_id"]) if row["asset_id"] else None,
                thumbnail_path=str(row["thumbnail_path"]) if row["thumbnail_path"] else None,
                is_custom=bool(int(row["is_custom"] or 0)),
            )
            for row in rows
            if row["person_id"]
        }

    def get_person_cover(self, person_id: str) -> PersonCoverRecord | None:
        if not person_id:
            return None
        return self.get_person_covers([person_id]).get(person_id)

    def sync_person_cover_defaults(
        self,
        cover_rows: Iterable[tuple[str, str | None, str | None, str | None, str | None]],
    ) -> None:
        rows = [
            (
                str(person_id),
                str(face_id) if face_id else None,
                str(face_key) if face_key else None,
                str(asset_id) if asset_id else None,
                str(thumbnail_path) if thumbnail_path else None,
                _utc_now_iso(),
            )
            for person_id, face_id, face_key, asset_id, thumbnail_path in cover_rows
            if person_id
        ]
        if not rows:
            return

        self.initialize()
        with closing(self._connect()) as conn:
            conn.executemany(
                """
                INSERT INTO person_covers (
                    person_id, face_id, face_key, asset_id, thumbnail_path, is_custom, updated_at
                ) VALUES (?, ?, ?, ?, ?, 0, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    face_id = excluded.face_id,
                    face_key = excluded.face_key,
                    asset_id = excluded.asset_id,
                    thumbnail_path = excluded.thumbnail_path,
                    updated_at = excluded.updated_at
                WHERE person_covers.is_custom = 0
                    AND (
                        COALESCE(person_covers.face_id, '') != COALESCE(excluded.face_id, '')
                        OR COALESCE(person_covers.face_key, '') != COALESCE(excluded.face_key, '')
                        OR COALESCE(person_covers.asset_id, '') != COALESCE(excluded.asset_id, '')
                        OR COALESCE(person_covers.thumbnail_path, '')
                            != COALESCE(excluded.thumbnail_path, '')
                    )
                """,
                rows,
            )
            conn.commit()

    def set_person_cover(
        self,
        person_id: str,
        *,
        face_id: str | None,
        face_key: str | None,
        asset_id: str | None,
        thumbnail_path: str | None,
    ) -> None:
        if not person_id:
            return

        self.initialize()
        updated_at = _utc_now_iso()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO person_covers (
                    person_id, face_id, face_key, asset_id, thumbnail_path, is_custom, updated_at
                ) VALUES (?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(person_id) DO UPDATE SET
                    face_id = excluded.face_id,
                    face_key = excluded.face_key,
                    asset_id = excluded.asset_id,
                    thumbnail_path = excluded.thumbnail_path,
                    is_custom = 1,
                    updated_at = excluded.updated_at
                """,
                (person_id, face_id, face_key, asset_id, thumbnail_path, updated_at),
            )
            conn.commit()

    def delete_person_cover(self, person_id: str) -> None:
        if not person_id:
            return
        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM person_covers WHERE person_id = ?", (person_id,))
            conn.commit()

    def create_group(self, member_person_ids: Iterable[object]) -> PeopleGroupRecord | None:
        members = _unique_group_members(member_person_ids)
        if len(members) < 2:
            return None

        self.initialize()
        member_key = _group_member_key(members)
        timestamp = _utc_now_iso()
        group_id = _group_id_for_member_key(member_key)
        with closing(self._connect()) as conn:
            existing = conn.execute(
                "SELECT group_id FROM people_groups WHERE member_key = ?",
                (member_key,),
            ).fetchone()
            if existing is not None:
                return self._group_from_id(conn, str(existing["group_id"]))

            conn.execute(
                """
                INSERT INTO people_groups (group_id, member_key, created_at, updated_at)
                VALUES (?, ?, ?, ?)
                """,
                (group_id, member_key, timestamp, timestamp),
            )
            conn.executemany(
                """
                INSERT INTO people_group_members (group_id, member_kind, member_id, position)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (group_id, member.kind, member.entity_id, index)
                    for index, member in enumerate(members)
                ],
            )
            self._ensure_group_order_row(conn, group_id, timestamp)
            conn.commit()
            return self._group_from_id(conn, group_id)

    def list_groups(self) -> list[PeopleGroupRecord]:
        self.initialize()
        with closing(self._connect()) as conn:
            rows = conn.execute("""
                SELECT group_id
                FROM people_groups
                LEFT JOIN group_card_orders USING (group_id)
                ORDER BY
                    CASE WHEN group_card_orders.sort_order IS NULL THEN 1 ELSE 0 END ASC,
                    group_card_orders.sort_order ASC,
                    people_groups.created_at ASC,
                    people_groups.group_id ASC
                """).fetchall()
            groups: list[PeopleGroupRecord] = []
            for row in rows:
                group = self._group_from_id(conn, str(row["group_id"]))
                if group is not None:
                    groups.append(group)
            return groups

    def list_group_ids_for_people(self, person_ids: Iterable[str]) -> list[str]:
        unique_ids = _unique_person_ids(person_ids)
        if not unique_ids:
            return []

        self.initialize()
        placeholders = ", ".join(["?"] * len(unique_ids))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT group_id
                FROM people_group_members
                WHERE member_kind = 'person' AND member_id IN ({placeholders})
                ORDER BY group_id ASC
                """,
                unique_ids,
            ).fetchall()
        return [str(row["group_id"]) for row in rows if row["group_id"]]

    def list_group_ids_for_pets(self, pet_ids: Iterable[str]) -> list[str]:
        unique_ids = _unique_person_ids(pet_ids)
        if not unique_ids:
            return []

        self.initialize()
        placeholders = ", ".join(["?"] * len(unique_ids))
        with closing(self._connect()) as conn:
            rows = conn.execute(
                f"""
                SELECT DISTINCT group_id
                FROM people_group_members
                WHERE member_kind = 'pet' AND member_id IN ({placeholders})
                ORDER BY group_id ASC
                """,
                unique_ids,
            ).fetchall()
        return [str(row["group_id"]) for row in rows if row["group_id"]]

    def get_group(self, group_id: str) -> PeopleGroupRecord | None:
        if not group_id:
            return None
        self.initialize()
        with closing(self._connect()) as conn:
            return self._group_from_id(conn, group_id)

    def delete_group(self, group_id: str) -> PeopleGroupRecord | None:
        if not group_id:
            return None
        self.initialize()
        with closing(self._connect()) as conn:
            group = self._group_from_id(conn, group_id)
            if group is None:
                return None
            self._delete_group(conn, group_id)
            conn.commit()
            return group

    def remove_person_from_groups(self, person_id: str) -> dict[str, str | None]:
        if not person_id:
            return {}

        self.initialize()
        updated_at = _utc_now_iso()
        with closing(self._connect()) as conn:
            redirects = self._remove_person_from_groups(
                conn,
                person_id=person_id,
                updated_at=updated_at,
            )
            conn.commit()
        return redirects

    def remap_pet_in_groups(self, source_pet_id: str, target_pet_id: str) -> dict[str, str | None]:
        if not source_pet_id or not target_pet_id or source_pet_id == target_pet_id:
            return {}
        self.initialize()
        updated_at = _utc_now_iso()
        with closing(self._connect()) as conn:
            self._remap_identity_card_order(conn, f"pet:{source_pet_id}", f"pet:{target_pet_id}")
            redirects = self._remap_groups_for_merged_entity(
                conn,
                member_kind="pet",
                source_entity_id=source_pet_id,
                target_entity_id=target_pet_id,
                updated_at=updated_at,
            )
            conn.commit()
        return redirects

    def remap_identity_in_groups(
        self,
        *,
        source_kind: str,
        source_id: str,
        target_kind: str,
        target_id: str,
    ) -> dict[str, str | None]:
        source_kind = str(source_kind or "").strip()
        target_kind = str(target_kind or "").strip()
        source_id = str(source_id or "").strip()
        target_id = str(target_id or "").strip()
        if (
            source_kind not in {"person", "pet"}
            or target_kind not in {"person", "pet"}
            or not source_id
            or not target_id
            or (source_kind == target_kind and source_id == target_id)
        ):
            return {}
        self.initialize()
        updated_at = _utc_now_iso()
        with closing(self._connect()) as conn:
            redirects = self._remap_groups_for_merged_identity(
                conn,
                source_kind=source_kind,
                source_id=source_id,
                target_kind=target_kind,
                target_id=target_id,
                updated_at=updated_at,
            )
            conn.commit()
        return redirects

    def add_identity_redirect(
        self,
        *,
        source_kind: str,
        source_id: str,
        target_kind: str,
        target_id: str,
    ) -> bool:
        source_kind = str(source_kind or "").strip()
        target_kind = str(target_kind or "").strip()
        source_id = str(source_id or "").strip()
        target_id = str(target_id or "").strip()
        if (
            source_kind not in {"person", "pet"}
            or target_kind not in {"person", "pet"}
            or not source_id
            or not target_id
            or (source_kind == target_kind and source_id == target_id)
        ):
            return False
        self.initialize()
        timestamp = _utc_now_iso()
        with closing(self._connect()) as conn:
            conn.execute(
                """
                INSERT INTO identity_redirects (
                    source_kind, source_id, target_kind, target_id, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(source_kind, source_id) DO UPDATE SET
                    target_kind = excluded.target_kind,
                    target_id = excluded.target_id,
                    updated_at = excluded.updated_at
                """,
                (source_kind, source_id, target_kind, target_id, timestamp),
            )
            conn.execute(
                """
                UPDATE identity_redirects
                SET target_kind = ?, target_id = ?, updated_at = ?
                WHERE target_kind = ? AND target_id = ?
                """,
                (target_kind, target_id, timestamp, source_kind, source_id),
            )
            self._remap_identity_card_order(
                conn, f"{source_kind}:{source_id}", f"{target_kind}:{target_id}"
            )
            conn.commit()
        return True

    def merge_identity_redirect_and_groups(
        self,
        *,
        source_kind: str,
        source_id: str,
        target_kind: str,
        target_id: str,
    ) -> IdentityMergeEnsureResult:
        """Persist a cross-kind redirect and its group remap atomically."""

        source_kind = str(source_kind or "").strip()
        target_kind = str(target_kind or "").strip()
        source_id = str(source_id or "").strip()
        target_id = str(target_id or "").strip()
        if (
            source_kind not in {"person", "pet"}
            or target_kind not in {"person", "pet"}
            or source_kind == target_kind
            or not source_id
            or not target_id
        ):
            return IdentityMergeEnsureResult(IdentityMergeEnsureStatus.CONFLICT, {})

        self.initialize()
        timestamp = _utc_now_iso()
        source_key = (source_kind, source_id)
        target_key = (target_kind, target_id)
        with closing(self._connect()) as conn:
            redirect_rows = conn.execute(
                """
                SELECT source_kind, source_id, target_kind, target_id
                FROM identity_redirects
                """
            ).fetchall()
            redirects = {
                (str(row["source_kind"]), str(row["source_id"])): (
                    str(row["target_kind"]),
                    str(row["target_id"]),
                )
                for row in redirect_rows
            }
            existing_target = redirects.get(source_key)
            if existing_target == target_key:
                return IdentityMergeEnsureResult(
                    IdentityMergeEnsureStatus.ALREADY_APPLIED,
                    {},
                )
            if existing_target is not None or target_key in redirects:
                return IdentityMergeEnsureResult(IdentityMergeEnsureStatus.CONFLICT, {})

            cursor = target_key
            visited = {source_key}
            while cursor in redirects:
                if cursor in visited:
                    return IdentityMergeEnsureResult(
                        IdentityMergeEnsureStatus.CONFLICT,
                        {},
                    )
                visited.add(cursor)
                cursor = redirects[cursor]

            conn.execute(
                """
                INSERT INTO identity_redirects (
                    source_kind, source_id, target_kind, target_id, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (source_kind, source_id, target_kind, target_id, timestamp),
            )
            conn.execute(
                """
                UPDATE identity_redirects
                SET target_kind = ?, target_id = ?, updated_at = ?
                WHERE target_kind = ? AND target_id = ?
                  AND NOT (source_kind = ? AND source_id = ?)
                """,
                (
                    target_kind,
                    target_id,
                    timestamp,
                    source_kind,
                    source_id,
                    source_kind,
                    source_id,
                ),
            )
            conn.execute(
                """
                UPDATE annotation_identity_assignments
                SET target_kind = ?, target_id = ?, updated_at = ?
                WHERE target_kind = ? AND target_id = ?
                """,
                (
                    target_kind,
                    target_id,
                    timestamp,
                    source_kind,
                    source_id,
                ),
            )
            group_redirects = self._remap_groups_for_merged_identity(
                conn,
                source_kind=source_kind,
                source_id=source_id,
                target_kind=target_kind,
                target_id=target_id,
                updated_at=timestamp,
            )
            self._remap_identity_card_order(
                conn, f"{source_kind}:{source_id}", f"{target_kind}:{target_id}"
            )
            conn.commit()
        return IdentityMergeEnsureResult(
            IdentityMergeEnsureStatus.APPLIED,
            group_redirects,
        )

    def get_identity_redirects(self) -> list[IdentityRedirectRecord]:
        self.initialize()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT source_kind, source_id, target_kind, target_id, updated_at
                FROM identity_redirects
                ORDER BY updated_at ASC, source_kind ASC, source_id ASC
                """
            ).fetchall()
        return [
            IdentityRedirectRecord(
                source_kind=str(row["source_kind"]),
                source_id=str(row["source_id"]),
                target_kind=str(row["target_kind"]),
                target_id=str(row["target_id"]),
                updated_at=str(row["updated_at"]),
            )
            for row in rows
        ]

    def set_annotation_identity_assignment(
        self,
        *,
        source_kind: str,
        source_annotation_id: str,
        target_kind: str,
        target_id: str,
        source_annotation_key: str | None = None,
    ) -> bool:
        if (
            source_kind not in {"person", "pet"}
            or target_kind not in {"person", "pet"}
            or not source_annotation_id
            or not target_id
        ):
            return False
        self.initialize()
        stable_key = source_annotation_key or self.annotation_identity_key(
            source_kind, source_annotation_id
        )
        with closing(self._connect()) as conn:
            if stable_key:
                conn.execute(
                    """
                    DELETE FROM annotation_identity_assignments
                    WHERE source_kind = ? AND source_annotation_key = ?
                      AND source_annotation_id != ?
                    """,
                    (source_kind, stable_key, source_annotation_id),
                )
            conn.execute(
                """
                INSERT INTO annotation_identity_assignments (
                    source_kind, source_annotation_id, source_annotation_key,
                    target_kind, target_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(source_kind, source_annotation_id) DO UPDATE SET
                    source_annotation_key = COALESCE(
                        excluded.source_annotation_key,
                        annotation_identity_assignments.source_annotation_key
                    ),
                    target_kind = excluded.target_kind,
                    target_id = excluded.target_id,
                    updated_at = excluded.updated_at
                """,
                (
                    source_kind,
                    source_annotation_id,
                    stable_key,
                    target_kind,
                    target_id,
                    _utc_now_iso(),
                ),
            )
            conn.commit()
        return True

    def clear_annotation_identity_assignment(
        self,
        source_kind: str,
        source_annotation_id: str,
        *,
        source_annotation_key: str | None = None,
    ) -> bool:
        if source_kind not in {"person", "pet"} or not source_annotation_id:
            return False
        self.initialize()
        stable_key = source_annotation_key or self.annotation_identity_key(
            source_kind, source_annotation_id
        )
        with closing(self._connect()) as conn:
            cursor = conn.execute(
                """
                DELETE FROM annotation_identity_assignments
                WHERE source_kind = ?
                  AND (source_annotation_id = ? OR source_annotation_key = ?)
                """,
                (source_kind, source_annotation_id, stable_key),
            )
            conn.commit()
        return int(cursor.rowcount or 0) > 0

    def get_annotation_identity_assignments(
        self, refs: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], tuple[str, str]]:
        normalized = tuple(
            dict.fromkeys(
                (str(kind), str(annotation_id))
                for kind, annotation_id in refs
                if kind in {"person", "pet"} and annotation_id
            )
        )
        if not normalized:
            return {}
        self.initialize()
        requested = set(normalized)
        refs_by_key: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for kind in ("person", "pet"):
            bindings = self._runtime_annotation_bindings(
                kind,
                annotation_ids=(ref[1] for ref in normalized if ref[0] == kind),
            )
            for annotation_id, stable_key in bindings.items():
                refs_by_key.setdefault((kind, stable_key), []).append((kind, annotation_id))
        rows: list[sqlite3.Row] = []
        with closing(self._connect()) as conn:
            for start in range(0, len(normalized), 400):
                chunk = normalized[start : start + 400]
                placeholders = ", ".join("(?, ?)" for _ in chunk)
                parameters = tuple(value for ref in chunk for value in ref)
                rows.extend(
                    conn.execute(
                        f"""
                        SELECT source_kind, source_annotation_id, source_annotation_key,
                               target_kind, target_id
                        FROM annotation_identity_assignments
                        WHERE (source_kind, source_annotation_id) IN ({placeholders})
                        """,
                        parameters,
                    ).fetchall()
                )
            stable_refs = tuple(refs_by_key)
            for start in range(0, len(stable_refs), 400):
                chunk = stable_refs[start : start + 400]
                placeholders = ", ".join("(?, ?)" for _ in chunk)
                rows.extend(
                    conn.execute(
                        f"""
                        SELECT source_kind, source_annotation_id, source_annotation_key,
                               target_kind, target_id
                        FROM annotation_identity_assignments
                        WHERE (source_kind, source_annotation_key) IN ({placeholders})
                        """,
                        tuple(value for ref in chunk for value in ref),
                    ).fetchall()
                )
        assignments = {}
        for row in rows:
            ref = (str(row["source_kind"]), str(row["source_annotation_id"]))
            target = (str(row["target_kind"]), str(row["target_id"]))
            if ref in requested:
                assignments[ref] = target
            for current_ref in refs_by_key.get(
                (str(row["source_kind"]), str(row["source_annotation_key"])), ()
            ):
                assignments[current_ref] = target
        return assignments

    def get_annotation_identity_assignments_for_targets(
        self, targets: Iterable[tuple[str, str]]
    ) -> dict[tuple[str, str], tuple[str, str]]:
        """Return per-annotation assignments whose effective target is requested."""

        normalized = tuple(
            dict.fromkeys(
                (str(kind), str(entity_id))
                for kind, entity_id in targets
                if kind in {"person", "pet"} and entity_id
            )
        )
        if not normalized:
            return {}
        self.initialize()
        rows: list[sqlite3.Row] = []
        with closing(self._connect()) as conn:
            for start in range(0, len(normalized), 400):
                chunk = normalized[start : start + 400]
                placeholders = ", ".join("(?, ?)" for _ in chunk)
                parameters = tuple(value for ref in chunk for value in ref)
                rows.extend(
                    conn.execute(
                        f"""
                        SELECT source_kind, source_annotation_id, source_annotation_key,
                               target_kind, target_id
                        FROM annotation_identity_assignments
                        WHERE (target_kind, target_id) IN ({placeholders})
                        """,
                        parameters,
                    ).fetchall()
                )
        refs_by_key: dict[tuple[str, str], list[tuple[str, str]]] = {}
        for kind in ("person", "pet"):
            bindings = self._runtime_annotation_bindings(
                kind,
                annotation_keys=(
                    str(row["source_annotation_key"])
                    for row in rows
                    if row["source_kind"] == kind and row["source_annotation_key"]
                ),
            )
            for annotation_id, stable_key in bindings.items():
                refs_by_key.setdefault((kind, stable_key), []).append((kind, annotation_id))
        assignments = {}
        for row in rows:
            kind = str(row["source_kind"])
            refs = refs_by_key.get(
                (kind, str(row["source_annotation_key"])),
                ((kind, str(row["source_annotation_id"])),),
            )
            for ref in refs:
                assignments[ref] = (str(row["target_kind"]), str(row["target_id"]))
        return assignments

    def annotation_identity_key(self, source_kind: str, annotation_id: str) -> str | None:
        """Resolve an automatic detection's durable key; manual faces keep their ID."""

        return self._runtime_annotation_bindings(
            source_kind, annotation_ids=(annotation_id,)
        ).get(annotation_id)

    def backfill_annotation_identity_keys(self, source_kind: str) -> None:
        """Capture legacy UUID assignments before replacing their runtime snapshot."""

        self.initialize()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT source_annotation_id FROM annotation_identity_assignments
                WHERE source_kind = ? AND source_annotation_key IS NULL
                """,
                (source_kind,),
            ).fetchall()
            bindings = self._runtime_annotation_bindings(
                source_kind,
                annotation_ids=(str(row["source_annotation_id"]) for row in rows),
            )
            conn.executemany(
                """
                UPDATE annotation_identity_assignments SET source_annotation_key = ?
                WHERE source_kind = ? AND source_annotation_id = ?
                  AND source_annotation_key IS NULL
                """,
                [(key, source_kind, annotation_id) for annotation_id, key in bindings.items()],
            )
            conn.commit()

    def _runtime_annotation_bindings(
        self,
        source_kind: str,
        *,
        annotation_ids: Iterable[str] = (),
        annotation_keys: Iterable[str] = (),
    ) -> dict[str, str]:
        ids = tuple(dict.fromkeys(value for value in annotation_ids if value))
        keys = tuple(dict.fromkeys(value for value in annotation_keys if value))
        if not ids and not keys:
            return {}
        if source_kind == "person":
            db_path = self._db_path.parent / "face_index.db"
            table, id_column, key_column = "faces", "face_id", "face_key"
        elif source_kind == "pet":
            db_path = self._db_path.parent.parent / "pets" / "pet_index.db"
            table, id_column, key_column = "pet_detections", "detection_id", "pet_key"
        else:
            return {}
        state_path = db_path.with_name("face_state.db" if source_kind == "person" else "pet_state.db")
        tables = ("faces", "persons") if source_kind == "person" else ("pet_detections", "pets")
        if not db_path.exists() and not has_saved_snapshot(state_path, table):
            return {}
        bindings = {}
        with closing(open_context_read(db_path, state_path, tables)) as conn:
            if conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name = ? UNION ALL SELECT 1 FROM sqlite_temp_master WHERE name = ?", (table, table)
            ).fetchone() is None:
                return {}
            for column, values in ((id_column, ids), (key_column, keys)):
                for start in range(0, len(values), 900):
                    chunk = values[start : start + 900]
                    placeholders = ", ".join("?" for _ in chunk)
                    for annotation_id, stable_key in conn.execute(
                        f"SELECT {id_column}, {key_column} FROM {table} "
                        f"WHERE {column} IN ({placeholders})",
                        chunk,
                    ):
                        if stable_key:
                            bindings[str(annotation_id)] = str(stable_key)
        return bindings

    def remap_identity_redirect_targets(
        self,
        *,
        target_kind: str,
        source_target_id: str,
        target_target_id: str,
    ) -> int:
        target_kind = str(target_kind or "").strip()
        source_target_id = str(source_target_id or "").strip()
        target_target_id = str(target_target_id or "").strip()
        if (
            target_kind not in {"person", "pet"}
            or not source_target_id
            or not target_target_id
            or source_target_id == target_target_id
        ):
            return 0
        self.initialize()
        updated_at = _utc_now_iso()
        with closing(self._connect()) as conn:
            cursor = self._remap_identity_redirect_targets(
                conn,
                target_kind=target_kind,
                source_target_id=source_target_id,
                target_target_id=target_target_id,
                updated_at=updated_at,
            )
            conn.commit()
        return int(cursor.rowcount or 0)

    def has_group_asset_cache(self, group_id: str) -> bool:
        if not group_id:
            return False
        self.initialize()
        with closing(self._connect()) as conn:
            row = conn.execute(
                "SELECT 1 FROM people_group_asset_cache WHERE group_id = ?",
                (group_id,),
            ).fetchone()
        return row is not None

    def get_group_asset_ids(self, group_id: str) -> list[str]:
        if not group_id:
            return []
        self.initialize()
        with closing(self._connect()) as conn:
            rows = conn.execute(
                """
                SELECT asset_id
                FROM people_group_assets
                WHERE group_id = ?
                ORDER BY position ASC, asset_id ASC
                """,
                (group_id,),
            ).fetchall()
        return [str(row["asset_id"]) for row in rows if row["asset_id"]]

    def replace_group_assets(
        self,
        group_id: str,
        asset_rows: Iterable[tuple[str, str]],
    ) -> None:
        if not group_id:
            return

        rows = [
            (str(asset_id), str(last_detected_at), index)
            for index, (asset_id, last_detected_at) in enumerate(asset_rows)
            if asset_id
        ]
        self.initialize()
        timestamp = _utc_now_iso()
        asset_ids = {asset_id for asset_id, _last_detected_at, _position in rows}
        fallback_cover_asset_id = rows[0][0] if rows else None
        with closing(self._connect()) as conn:
            group_exists = conn.execute(
                "SELECT 1 FROM people_groups WHERE group_id = ?",
                (group_id,),
            ).fetchone()
            if group_exists is None:
                return
            existing_cache = conn.execute(
                """
                SELECT cover_asset_id, cover_is_custom
                FROM people_group_asset_cache
                WHERE group_id = ?
                """,
                (group_id,),
            ).fetchone()
            cover_asset_id = fallback_cover_asset_id
            cover_is_custom = 0
            if existing_cache is not None and int(existing_cache["cover_is_custom"]) == 1:
                existing_cover_asset_id = str(existing_cache["cover_asset_id"] or "")
                if existing_cover_asset_id in asset_ids:
                    cover_asset_id = existing_cover_asset_id
                    cover_is_custom = 1

            conn.execute("DELETE FROM people_group_assets WHERE group_id = ?", (group_id,))
            conn.executemany(
                """
                INSERT INTO people_group_assets (
                    group_id, asset_id, position, last_detected_at
                ) VALUES (?, ?, ?, ?)
                """,
                [
                    (group_id, asset_id, position, last_detected_at)
                    for asset_id, last_detected_at, position in rows
                ],
            )
            conn.execute(
                """
                INSERT INTO people_group_asset_cache (
                    group_id, asset_count, cover_asset_id, cover_is_custom, updated_at
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    asset_count = excluded.asset_count,
                    cover_asset_id = excluded.cover_asset_id,
                    cover_is_custom = excluded.cover_is_custom,
                    updated_at = excluded.updated_at
                """,
                (group_id, len(rows), cover_asset_id, cover_is_custom, timestamp),
            )
            conn.commit()

    def get_group_cover_asset_id(self, group_id: str) -> str | None:
        if not group_id:
            return None
        self.initialize()
        with closing(self._connect()) as conn:
            row = conn.execute(
                """
                SELECT cover_asset_id
                FROM people_group_asset_cache
                WHERE group_id = ?
                """,
                (group_id,),
            ).fetchone()
        if row is None or not row["cover_asset_id"]:
            return None
        return str(row["cover_asset_id"])

    def set_group_cover_asset(self, group_id: str, asset_id: str) -> bool:
        if not group_id or not asset_id:
            return False

        self.initialize()
        updated_at = _utc_now_iso()
        with closing(self._connect()) as conn:
            asset_exists = conn.execute(
                """
                SELECT 1
                FROM people_group_assets
                WHERE group_id = ? AND asset_id = ?
                """,
                (group_id, asset_id),
            ).fetchone()
            if asset_exists is None:
                return False
            count_row = conn.execute(
                """
                SELECT COUNT(*) AS asset_count
                FROM people_group_assets
                WHERE group_id = ?
                """,
                (group_id,),
            ).fetchone()
            asset_count = int(count_row["asset_count"]) if count_row is not None else 0
            conn.execute(
                """
                INSERT INTO people_group_asset_cache (
                    group_id, asset_count, cover_asset_id, cover_is_custom, updated_at
                ) VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(group_id) DO UPDATE SET
                    asset_count = excluded.asset_count,
                    cover_asset_id = excluded.cover_asset_id,
                    cover_is_custom = 1,
                    updated_at = excluded.updated_at
                """,
                (group_id, asset_count, asset_id, updated_at),
            )
            conn.commit()
        return True

    def _remap_groups_for_merged_person(
        self,
        conn: sqlite3.Connection,
        *,
        source_person_id: str,
        target_person_id: str,
        updated_at: str,
    ) -> dict[str, str | None]:
        return self._remap_groups_for_merged_entity(
            conn,
            member_kind="person",
            source_entity_id=source_person_id,
            target_entity_id=target_person_id,
            updated_at=updated_at,
        )

    def _remap_groups_for_merged_entity(
        self,
        conn: sqlite3.Connection,
        *,
        member_kind: str,
        source_entity_id: str,
        target_entity_id: str,
        updated_at: str,
    ) -> dict[str, str | None]:
        affected = conn.execute(
            """
            SELECT DISTINCT group_id
            FROM people_group_members
            WHERE member_kind = ? AND member_id IN (?, ?)
            ORDER BY group_id ASC
            """,
            (member_kind, source_entity_id, target_entity_id),
        ).fetchall()
        if not affected:
            return {}

        redirects: dict[str, str | None] = {}
        for row in affected:
            group_id = str(row["group_id"])
            group = self._group_from_id(conn, group_id)
            if group is None:
                continue
            next_members = _unique_group_members(
                (
                    member.kind,
                    target_entity_id
                    if member.kind == member_kind and member.entity_id == source_entity_id
                    else member.entity_id,
                )
                for member in group.member_entities
            )
            if len(next_members) < 2:
                self._delete_group(conn, group_id)
                redirects[group_id] = None
                continue

            next_member_key = _group_member_key(next_members)
            if next_member_key == group.member_key:
                continue

            duplicate = conn.execute(
                """
                SELECT group_id
                FROM people_groups
                WHERE member_key = ? AND group_id != ?
                """,
                (next_member_key, group_id),
            ).fetchone()
            if duplicate is not None:
                target_group_id = str(duplicate["group_id"])
                self._transfer_group_cover_if_needed(
                    conn,
                    source_group_id=group_id,
                    target_group_id=target_group_id,
                    updated_at=updated_at,
                )
                self._delete_group(conn, group_id)
                redirects[group_id] = target_group_id
                continue

            conn.execute(
                """
                UPDATE people_groups
                SET member_key = ?, updated_at = ?
                WHERE group_id = ?
                """,
                (next_member_key, updated_at, group_id),
            )
            conn.execute("DELETE FROM people_group_members WHERE group_id = ?", (group_id,))
            conn.executemany(
                """
                INSERT INTO people_group_members (group_id, member_kind, member_id, position)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (group_id, member.kind, member.entity_id, index)
                    for index, member in enumerate(next_members)
                ],
            )
        return redirects

    def _remap_identity_redirect_targets(
        self,
        conn: sqlite3.Connection,
        *,
        target_kind: str,
        source_target_id: str,
        target_target_id: str,
        updated_at: str,
    ) -> sqlite3.Cursor:
        cursor = conn.execute(
            """
            UPDATE identity_redirects
            SET target_id = ?, updated_at = ?
            WHERE target_kind = ? AND target_id = ?
            """,
            (target_target_id, updated_at, target_kind, source_target_id),
        )
        conn.execute(
            """
            UPDATE annotation_identity_assignments
            SET target_id = ?, updated_at = ?
            WHERE target_kind = ? AND target_id = ?
            """,
            (target_target_id, updated_at, target_kind, source_target_id),
        )
        return cursor

    def _remap_groups_for_merged_identity(
        self,
        conn: sqlite3.Connection,
        *,
        source_kind: str,
        source_id: str,
        target_kind: str,
        target_id: str,
        updated_at: str,
    ) -> dict[str, str | None]:
        affected = conn.execute(
            """
            SELECT DISTINCT group_id
            FROM people_group_members
            WHERE (member_kind = ? AND member_id = ?)
               OR (member_kind = ? AND member_id = ?)
            ORDER BY group_id ASC
            """,
            (source_kind, source_id, target_kind, target_id),
        ).fetchall()
        if not affected:
            return {}

        redirects: dict[str, str | None] = {}
        for row in affected:
            group_id = str(row["group_id"])
            group = self._group_from_id(conn, group_id)
            if group is None:
                continue
            next_members = _unique_group_members(
                (
                    target_kind if member.kind == source_kind and member.entity_id == source_id else member.kind,
                    target_id if member.kind == source_kind and member.entity_id == source_id else member.entity_id,
                )
                for member in group.member_entities
            )
            if len(next_members) < 2:
                self._delete_group(conn, group_id)
                redirects[group_id] = None
                continue

            next_member_key = _group_member_key(next_members)
            if next_member_key == group.member_key:
                continue

            duplicate = conn.execute(
                """
                SELECT group_id
                FROM people_groups
                WHERE member_key = ? AND group_id != ?
                """,
                (next_member_key, group_id),
            ).fetchone()
            if duplicate is not None:
                target_group_id = str(duplicate["group_id"])
                self._transfer_group_cover_if_needed(
                    conn,
                    source_group_id=group_id,
                    target_group_id=target_group_id,
                    updated_at=updated_at,
                )
                self._delete_group(conn, group_id)
                redirects[group_id] = target_group_id
                continue

            conn.execute(
                """
                UPDATE people_groups
                SET member_key = ?, updated_at = ?
                WHERE group_id = ?
                """,
                (next_member_key, updated_at, group_id),
            )
            conn.execute("DELETE FROM people_group_members WHERE group_id = ?", (group_id,))
            conn.executemany(
                """
                INSERT INTO people_group_members (group_id, member_kind, member_id, position)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (group_id, member.kind, member.entity_id, index)
                    for index, member in enumerate(next_members)
                ],
            )
            redirects[group_id] = group_id
        return redirects

    def _transfer_group_cover_if_needed(
        self,
        conn: sqlite3.Connection,
        *,
        source_group_id: str,
        target_group_id: str,
        updated_at: str,
    ) -> None:
        source_cache = conn.execute(
            """
            SELECT asset_count, cover_asset_id, cover_is_custom
            FROM people_group_asset_cache
            WHERE group_id = ?
            """,
            (source_group_id,),
        ).fetchone()
        if source_cache is None or int(source_cache["cover_is_custom"] or 0) != 1:
            return

        target_cache = conn.execute(
            """
            SELECT asset_count, cover_is_custom
            FROM people_group_asset_cache
            WHERE group_id = ?
            """,
            (target_group_id,),
        ).fetchone()
        if target_cache is not None and int(target_cache["cover_is_custom"] or 0) == 1:
            return

        asset_count = int(target_cache["asset_count"]) if target_cache is not None else 0
        conn.execute(
            """
            INSERT INTO people_group_asset_cache (
                group_id, asset_count, cover_asset_id, cover_is_custom, updated_at
            ) VALUES (?, ?, ?, 1, ?)
            ON CONFLICT(group_id) DO UPDATE SET
                asset_count = excluded.asset_count,
                cover_asset_id = excluded.cover_asset_id,
                cover_is_custom = 1,
                updated_at = excluded.updated_at
            """,
            (
                target_group_id,
                asset_count,
                source_cache["cover_asset_id"],
                updated_at,
            ),
        )

    def _remove_person_from_groups(
        self,
        conn: sqlite3.Connection,
        *,
        person_id: str,
        updated_at: str,
    ) -> dict[str, str | None]:
        affected = conn.execute(
            """
            SELECT DISTINCT group_id
            FROM people_group_members
            WHERE member_kind = 'person' AND member_id = ?
            ORDER BY group_id ASC
            """,
            (person_id,),
        ).fetchall()
        if not affected:
            return {}

        redirects: dict[str, str | None] = {}
        for row in affected:
            group_id = str(row["group_id"])
            group = self._group_from_id(conn, group_id)
            if group is None:
                continue
            next_members = _unique_group_members(
                (member.kind, member.entity_id)
                for member in group.member_entities
                if not (member.kind == "person" and member.entity_id == person_id)
            )
            if len(next_members) < 2:
                self._delete_group(conn, group_id)
                redirects[group_id] = None
                continue

            next_member_key = _group_member_key(next_members)
            if next_member_key == group.member_key:
                continue

            duplicate = conn.execute(
                """
                SELECT group_id
                FROM people_groups
                WHERE member_key = ? AND group_id != ?
                """,
                (next_member_key, group_id),
            ).fetchone()
            if duplicate is not None:
                target_group_id = str(duplicate["group_id"])
                self._transfer_group_cover_if_needed(
                    conn,
                    source_group_id=group_id,
                    target_group_id=target_group_id,
                    updated_at=updated_at,
                )
                self._delete_group(conn, group_id)
                redirects[group_id] = target_group_id
                continue

            conn.execute(
                """
                UPDATE people_groups
                SET member_key = ?, updated_at = ?
                WHERE group_id = ?
                """,
                (next_member_key, updated_at, group_id),
            )
            conn.execute("DELETE FROM people_group_members WHERE group_id = ?", (group_id,))
            conn.executemany(
                """
                INSERT INTO people_group_members (group_id, member_kind, member_id, position)
                VALUES (?, ?, ?, ?)
                """,
                [
                    (group_id, member.kind, member.entity_id, index)
                    for index, member in enumerate(next_members)
                ],
            )
        return redirects

    def delete_person_state(self, person_id: str) -> None:
        if not person_id:
            return

        self.initialize()
        with closing(self._connect()) as conn:
            conn.execute("DELETE FROM person_covers WHERE person_id = ?", (person_id,))
            conn.execute("DELETE FROM person_card_orders WHERE person_id = ?", (person_id,))
            conn.execute("DELETE FROM hidden_people WHERE person_id = ?", (person_id,))
            conn.execute("DELETE FROM person_profiles WHERE person_id = ?", (person_id,))
            conn.execute(
                "DELETE FROM person_identity_promotions WHERE person_id = ?",
                (person_id,),
            )
            conn.commit()

    @staticmethod
    def _ensure_group_order_row(
        conn: sqlite3.Connection,
        group_id: str,
        updated_at: str,
    ) -> None:
        row = conn.execute(
            "SELECT 1 FROM group_card_orders WHERE group_id = ?",
            (group_id,),
        ).fetchone()
        if row is not None:
            return
        max_order = conn.execute(
            "SELECT MAX(sort_order) AS max_order FROM group_card_orders"
        ).fetchone()
        next_order = int(max_order["max_order"]) + 1 if max_order and max_order["max_order"] is not None else 0
        conn.execute(
            """
            INSERT INTO group_card_orders (group_id, sort_order, updated_at)
            VALUES (?, ?, ?)
            """,
            (group_id, next_order, updated_at),
        )

    @staticmethod
    def _delete_group(conn: sqlite3.Connection, group_id: str) -> None:
        conn.execute("DELETE FROM group_card_orders WHERE group_id = ?", (group_id,))
        conn.execute("DELETE FROM people_groups WHERE group_id = ?", (group_id,))

    @staticmethod
    def _group_from_id(
        conn: sqlite3.Connection,
        group_id: str,
    ) -> PeopleGroupRecord | None:
        row = conn.execute(
            """
            SELECT group_id, member_key, created_at, updated_at
            FROM people_groups
            WHERE group_id = ?
            """,
            (group_id,),
        ).fetchone()
        if row is None:
            return None

        members = conn.execute(
            """
            SELECT member_kind, member_id
            FROM people_group_members
            WHERE group_id = ?
            ORDER BY position ASC, member_kind ASC, member_id ASC
            """,
            (group_id,),
        ).fetchall()
        member_entities = tuple(
            IdentityGroupMember(
                kind=str(member["member_kind"] or "person"),
                entity_id=str(member["member_id"]),
            )
            for member in members
            if member["member_id"]
        )
        if len(member_entities) < 2:
            return None
        member_person_ids = tuple(
            member.entity_id for member in member_entities if member.kind == "person"
        )
        return PeopleGroupRecord(
            group_id=str(row["group_id"]),
            member_person_ids=member_person_ids,
            member_key=str(row["member_key"]),
            created_at=str(row["created_at"]),
            updated_at=str(row["updated_at"]),
            member_entities=member_entities,
        )

    def _connect(self) -> sqlite3.Connection:
        conn = connect_sqlite(self._db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        configure_sqlite_connection(conn, self._db_path, foreign_keys=True, wal=True)
        return conn

    @staticmethod
    def _create_schema(conn: sqlite3.Connection) -> None:
        promotion_table_existed = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' "
                "AND name = 'person_identity_promotions'"
            ).fetchone()
        )
        face_keys_table_existed = bool(
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'face_keys'"
            ).fetchone()
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS person_profiles (
                person_id TEXT PRIMARY KEY,
                name TEXT,
                center_embedding BLOB,
                embedding_dim INTEGER NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                sample_count INTEGER NOT NULL DEFAULT 0,
                profile_state TEXT NOT NULL DEFAULT 'unstable'
            )
            """)
        FaceStateRepository._ensure_column(
            conn,
            "person_profiles",
            "sample_count",
            "INTEGER NOT NULL DEFAULT 0",
        )
        FaceStateRepository._ensure_column(
            conn,
            "person_profiles",
            "profile_state",
            "TEXT NOT NULL DEFAULT 'unstable'",
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS person_identity_promotions (
                person_id TEXT PRIMARY KEY,
                evidence_asset_count INTEGER NOT NULL DEFAULT 0,
                promotion_state TEXT NOT NULL DEFAULT 'candidate',
                updated_at TEXT NOT NULL
            )
            """
        )
        if not promotion_table_existed:
            if face_keys_table_existed:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO person_identity_promotions (
                        person_id, evidence_asset_count, promotion_state, updated_at
                    )
                    SELECT
                        profile.person_id,
                        COALESCE(keys.evidence_asset_count, 0),
                        'legacy_visible',
                        profile.updated_at
                    FROM person_profiles AS profile
                    LEFT JOIN (
                        SELECT person_id, COUNT(DISTINCT asset_id) AS evidence_asset_count
                        FROM face_keys
                        GROUP BY person_id
                    ) AS keys ON keys.person_id = profile.person_id
                    """
                )
            else:
                conn.execute(
                    """
                INSERT OR IGNORE INTO person_identity_promotions (
                    person_id, evidence_asset_count, promotion_state, updated_at
                )
                SELECT person_id, sample_count, 'legacy_visible', updated_at
                FROM person_profiles
                    """
                )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS face_keys (
                face_key TEXT PRIMARY KEY,
                person_id TEXT NOT NULL,
                asset_id TEXT NOT NULL,
                asset_rel TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """)
        conn.execute("CREATE INDEX IF NOT EXISTS idx_face_keys_person_id ON face_keys(person_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_face_keys_asset_id ON face_keys(asset_id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS rejected_face_keys (
                face_key TEXT PRIMARY KEY,
                asset_id TEXT NOT NULL,
                asset_rel TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_rejected_face_keys_asset_id "
            "ON rejected_face_keys(asset_id)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS person_covers (
                person_id TEXT PRIMARY KEY,
                face_id TEXT,
                face_key TEXT,
                asset_id TEXT,
                thumbnail_path TEXT,
                is_custom INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_person_covers_face_key " "ON person_covers(face_key)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_person_covers_asset_id " "ON person_covers(asset_id)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS person_card_orders (
                person_id TEXT PRIMARY KEY,
                sort_order INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_person_card_orders_sort_order "
            "ON person_card_orders(sort_order)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS identity_card_orders (
                identity_key TEXT PRIMARY KEY,
                sort_order INTEGER NOT NULL
            )
            """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS group_card_orders (
                group_id TEXT PRIMARY KEY,
                sort_order INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_group_card_orders_sort_order "
            "ON group_card_orders(sort_order)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS hidden_people (
                person_id TEXT PRIMARY KEY,
                updated_at TEXT NOT NULL
            )
            """)
        FaceStateRepository._drop_legacy_manual_faces(conn)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS manual_faces (
                face_id TEXT PRIMARY KEY,
                asset_id TEXT NOT NULL,
                asset_rel TEXT NOT NULL,
                box_x INTEGER NOT NULL,
                box_y INTEGER NOT NULL,
                box_w INTEGER NOT NULL,
                box_h INTEGER NOT NULL,
                thumbnail_path TEXT,
                person_id TEXT NOT NULL,
                created_at TEXT NOT NULL,
                image_width INTEGER NOT NULL,
                image_height INTEGER NOT NULL
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_manual_faces_asset_id "
            "ON manual_faces(asset_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_manual_faces_person_id "
            "ON manual_faces(person_id)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS people_groups (
                group_id TEXT PRIMARY KEY,
                member_key TEXT NOT NULL UNIQUE,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS people_group_members (
                group_id TEXT NOT NULL REFERENCES people_groups(group_id) ON DELETE CASCADE,
                member_kind TEXT NOT NULL DEFAULT 'person',
                member_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                PRIMARY KEY (group_id, member_kind, member_id)
            )
            """)
        FaceStateRepository._ensure_group_member_schema(conn)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_people_group_members_group_id "
            "ON people_group_members(group_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_people_group_members_entity "
            "ON people_group_members(member_kind, member_id)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS people_group_asset_cache (
                group_id TEXT PRIMARY KEY REFERENCES people_groups(group_id) ON DELETE CASCADE,
                asset_count INTEGER NOT NULL,
                cover_asset_id TEXT,
                cover_is_custom INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            )
            """)
        FaceStateRepository._ensure_column(
            conn,
            "people_group_asset_cache",
            "cover_is_custom",
            "INTEGER NOT NULL DEFAULT 0",
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS people_group_assets (
                group_id TEXT NOT NULL REFERENCES people_groups(group_id) ON DELETE CASCADE,
                asset_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                last_detected_at TEXT NOT NULL,
                PRIMARY KEY (group_id, asset_id)
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_people_group_assets_group_id "
            "ON people_group_assets(group_id)"
        )
        conn.execute("""
            CREATE TABLE IF NOT EXISTS identity_redirects (
                source_kind TEXT NOT NULL,
                source_id TEXT NOT NULL,
                target_kind TEXT NOT NULL,
                target_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (source_kind, source_id)
            )
            """)
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_identity_redirects_target "
            "ON identity_redirects(target_kind, target_id)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS annotation_identity_assignments (
                source_kind TEXT NOT NULL,
                source_annotation_id TEXT NOT NULL,
                source_annotation_key TEXT,
                target_kind TEXT NOT NULL,
                target_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (source_kind, source_annotation_id)
            )
            """
        )
        FaceStateRepository._ensure_column(
            conn, "annotation_identity_assignments", "source_annotation_key", "TEXT"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_annotation_identity_assignment_key "
            "ON annotation_identity_assignments(source_kind, source_annotation_key)"
        )
        conn.execute(
            """
            CREATE INDEX IF NOT EXISTS idx_annotation_identity_assignment_target
            ON annotation_identity_assignments(target_kind, target_id)
            """
        )

    @staticmethod
    def _ensure_group_member_schema(conn: sqlite3.Connection) -> None:
        columns = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(people_group_members)").fetchall()
        }
        if {"member_kind", "member_id"}.issubset(columns):
            return
        if "person_id" not in columns:
            return
        legacy_rows = [
            (
                str(row["group_id"]),
                str(row["person_id"]).strip(),
                int(row["position"] or 0),
            )
            for row in conn.execute(
                """
                SELECT group_id, person_id, position
                FROM people_group_members
                WHERE person_id IS NOT NULL AND TRIM(person_id) != ''
                ORDER BY group_id ASC, position ASC, person_id ASC
                """
            ).fetchall()
            if row["group_id"]
        ]
        conn.execute("ALTER TABLE people_group_members RENAME TO people_group_members_legacy")
        conn.execute("""
            CREATE TABLE people_group_members (
                group_id TEXT NOT NULL REFERENCES people_groups(group_id) ON DELETE CASCADE,
                member_kind TEXT NOT NULL DEFAULT 'person',
                member_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                PRIMARY KEY (group_id, member_kind, member_id)
            )
            """)
        conn.executemany(
            """
            INSERT OR IGNORE INTO people_group_members (
                group_id, member_kind, member_id, position
            )
            VALUES (?, 'person', ?, ?)
            """,
            legacy_rows,
        )
        member_ids_by_group: dict[str, list[tuple[str, str]]] = {}
        for group_id, person_id, _position in legacy_rows:
            member_ids_by_group.setdefault(group_id, []).append(("person", person_id))
        for group_id, members in member_ids_by_group.items():
            member_key = _group_member_key(members)
            if member_key:
                conn.execute(
                    "UPDATE people_groups SET member_key = ? WHERE group_id = ?",
                    (member_key, group_id),
                )
        conn.execute("DROP TABLE people_group_members_legacy")

    @staticmethod
    def _drop_legacy_manual_faces(conn: sqlite3.Connection) -> None:
        columns = {
            str(row["name"])
            for row in conn.execute("PRAGMA table_info(manual_faces)").fetchall()
        }
        if not columns:
            return
        expected = {
            "face_id",
            "asset_id",
            "asset_rel",
            "box_x",
            "box_y",
            "box_w",
            "box_h",
            "thumbnail_path",
            "person_id",
            "created_at",
            "image_width",
            "image_height",
        }
        legacy = {
            "face_key",
            "confidence",
            "embedding",
            "embedding_dim",
            "detected_at",
            "is_manual",
        }
        if columns & legacy or not expected.issubset(columns):
            conn.execute("DROP TABLE manual_faces")

    @staticmethod
    def _ensure_column(
        conn: sqlite3.Connection,
        table_name: str,
        column_name: str,
        definition: str,
    ) -> None:
        columns = {
            str(row["name"]) for row in conn.execute(f"PRAGMA table_info({table_name})").fetchall()
        }
        if column_name not in columns:
            conn.execute(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {definition}")

    @staticmethod
    def _manual_face_from_row(row: sqlite3.Row) -> ManualFaceRecord:
        return ManualFaceRecord(
            face_id=str(row["face_id"]),
            asset_id=str(row["asset_id"]),
            asset_rel=str(row["asset_rel"]),
            box_x=int(row["box_x"]),
            box_y=int(row["box_y"]),
            box_w=int(row["box_w"]),
            box_h=int(row["box_h"]),
            thumbnail_path=str(row["thumbnail_path"]) if row["thumbnail_path"] else None,
            person_id=str(row["person_id"]),
            created_at=str(row["created_at"]),
            image_width=int(row["image_width"]),
            image_height=int(row["image_height"]),
        )
