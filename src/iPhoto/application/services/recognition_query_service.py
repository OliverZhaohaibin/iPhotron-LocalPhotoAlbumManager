"""Library-scoped, read-only People/Pets query surface."""

from __future__ import annotations

import threading
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from iPhoto.domain.recognition_availability import IdentityAvailability
from iPhoto.application.ports.recognition_queries import RecognitionAssetQueryPort

from iPhoto.people.repository import AssetFaceAnnotation, PeopleGroupSummary, PersonSummary
from iPhoto.people.service import PeopleService
from iPhoto.pets.records import AssetPetAnnotation, PetSummary
from iPhoto.pets.service import PetService


@dataclass(frozen=True, slots=True)
class RecognitionIdentityCandidate:
    identity_key: str
    name: str
    thumbnail_path: Path | None
    count: int


@dataclass(frozen=True, slots=True)
class RecognitionDashboardSnapshot:
    library_root: Path
    revision: int
    include_hidden: bool
    people: tuple[PersonSummary, ...]
    groups: tuple[PeopleGroupSummary, ...]
    pets: tuple[PetSummary, ...]
    pending_people: int
    pending_pets: int
    identity_order: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class RecognitionOverlaySnapshot:
    library_root: Path
    revision: int
    asset_id: str
    faces: tuple[AssetFaceAnnotation, ...]
    pets: tuple[AssetPetAnnotation, ...]
    candidates: tuple[RecognitionIdentityCandidate, ...]


@dataclass(frozen=True, slots=True)
class RecognitionAssetAnnotations:
    library_root: Path
    revision: int
    asset_id: str
    faces: tuple[AssetFaceAnnotation, ...]
    pets: tuple[AssetPetAnnotation, ...]


class RecognitionQueryService:
    """Compose recognition reads and cache them by library revision.

    Concurrent callers share one cache-miss load per revision. SQLite reads
    happen outside the cache lock so GUI-thread invalidation never waits for a
    background dashboard or overlay query to finish.
    """

    def __init__(
        self,
        library_root: Path,
        *,
        people_service: PeopleService,
        pet_service: PetService,
        asset_queries: RecognitionAssetQueryPort | None = None,
    ) -> None:
        self._library_root = Path(library_root)
        self._people_service = people_service
        self._pet_service = pet_service
        self._revision = 0
        self._dashboard_cache: dict[tuple[bool, int], RecognitionDashboardSnapshot] = {}
        self._candidate_cache: dict[tuple[bool, int], tuple[RecognitionIdentityCandidate, ...]] = {}
        self._annotation_cache: dict[str, RecognitionAssetAnnotations] = {}
        self._lock = threading.RLock()
        self._cache_changed = threading.Condition(self._lock)
        self._dashboard_loads: set[tuple[bool, int]] = set()
        self._asset_queries = asset_queries
        self._asset_listeners = set()
        self._last_dashboard = {}
        if asset_queries is not None:
            asset_queries.subscribe_asset_changes(self._on_assets_changed)

    def close(self) -> None:
        if self._asset_queries is not None:
            self._asset_queries.unsubscribe_asset_changes(self._on_assets_changed)
        self._asset_listeners.clear()

    def repair_cover_thumbnail(self, path: Path) -> bool:
        return self._asset_queries is not None and self._asset_queries.repair_recognition_thumbnail(
            path
        )

    def subscribe_assets_changed(self, callback) -> None:
        with self._lock:
            self._asset_listeners.add(callback)

    def unsubscribe_assets_changed(self, callback) -> None:
        with self._lock:
            self._asset_listeners.discard(callback)

    def _on_assets_changed(self) -> None:
        self.invalidate()
        with self._lock:
            callbacks = tuple(self._asset_listeners)
        for callback in callbacks:
            callback(self)

    def validate_identity_availability(self, identity) -> IdentityAvailability:
        key = str(getattr(identity, "key", identity))
        revision = self.revision
        try:
            if self._asset_queries is None or self._asset_queries.check_asset_presence(()).unknown:
                return IdentityAvailability(
                    self._library_root, key, "unknown", recognition_revision=revision
                )
            # A partial fallback remains useful for display, but its absence of
            # members cannot authorize removing a pin. Capture membership under
            # the same lease as native writes and recovery.
            ids = None
            with self._people_service.recognition_availability_scope() as complete:
                if complete:
                    ids = self._identity_asset_ids(key)
                elif complete is None:
                    return IdentityAvailability(
                        self._library_root, key, "unknown", recognition_revision=revision
                    )
            # Pin checks are feature-reader work too. Preserve model-free cold
            # restore outside the read lease; desktop foreground preparation is
            # still forbidden by the session's projection_work_allowed policy.
            if ids is None:
                self._people_service.prepare_projection_read()
                self._pet_service.prepare_projection_read()
                with self._people_service.recognition_availability_scope() as complete:
                    if not complete:
                        return IdentityAvailability(
                            self._library_root, key, "unknown", recognition_revision=revision
                        )
                    ids = self._identity_asset_ids(key)
            # Filesystem IO must not hold up GUI edits or session shutdown.
            # Recheck source completeness and membership after that IO instead.
            presence = self._asset_queries.check_asset_presence(ids)
            with self._people_service.recognition_availability_scope() as complete:
                stable = complete is True and set(ids) == set(self._identity_asset_ids(key))
            state = (
                "unknown"
                if not stable or presence.unknown or revision != self.revision
                else ("available" if presence.asset_ids else "empty")
            )
            return IdentityAvailability(
                self._library_root, key, state, presence.asset_ids, presence.revision, revision
            )
        except (OSError, sqlite3.Error, ValueError, RuntimeError):
            return IdentityAvailability(
                self._library_root, key, "unknown", recognition_revision=revision
            )

    def _identity_asset_ids(self, key: str) -> list[str]:
        kind, entity_id = key.split(":", 1)
        if kind == "person":
            ids = self._people_service.cluster_asset_ids(entity_id, include_unavailable=True)
        elif kind == "pet":
            ids = self._pet_service.pet_asset_ids(entity_id, include_unavailable=True)
        elif kind == "group":
            ids = self._people_service.group_asset_ids(
                entity_id,
                include_unavailable=True,
                use_cache=False,
            )
        else:
            raise ValueError("Unsupported identity")
        return ids

    @property
    def library_root(self) -> Path:
        return self._library_root

    @property
    def revision(self) -> int:
        with self._lock:
            return self._revision

    def load_dashboard(self, include_hidden: bool = False) -> RecognitionDashboardSnapshot:
        include_hidden = bool(include_hidden)
        while True:
            with self._cache_changed:
                revision = self._revision
                key = (include_hidden, revision)
                cached = self._dashboard_cache.get(key)
                if cached is not None:
                    return cached
                if key in self._dashboard_loads:
                    self._cache_changed.wait()
                    continue
                self._dashboard_loads.add(key)

            try:
                snapshot, candidates = self._read_dashboard(
                    include_hidden=include_hidden,
                    revision=revision,
                )
            except Exception:
                with self._cache_changed:
                    self._dashboard_loads.discard(key)
                    self._cache_changed.notify_all()
                raise

            with self._cache_changed:
                self._dashboard_loads.discard(key)
                if revision == self._revision:
                    self._dashboard_cache[key] = snapshot
                    self._candidate_cache[key] = candidates
                    self._last_dashboard[include_hidden] = snapshot
                    self._cache_changed.notify_all()
                    return snapshot
                self._cache_changed.notify_all()

    def load_overlay(
        self,
        asset_id: str,
        include_hidden: bool = False,
    ) -> RecognitionOverlaySnapshot:
        annotations = self.load_asset_annotations(asset_id)
        candidates = self.load_identity_candidates(include_hidden=include_hidden)
        return RecognitionOverlaySnapshot(
            library_root=self._library_root,
            revision=max(annotations.revision, self.revision),
            asset_id=annotations.asset_id,
            faces=annotations.faces,
            pets=annotations.pets,
            candidates=candidates,
        )

    def load_asset_annotations(self, asset_id: str) -> RecognitionAssetAnnotations:
        """Read only face/pet boxes for one asset, without dashboard queries."""

        normalized_id = str(asset_id or "")
        with self._lock:
            cached = self._annotation_cache.get(normalized_id)
            if cached is not None:
                return cached
            revision = self._revision
        faces = tuple(self._people_service.list_asset_face_annotations(normalized_id))
        pets = tuple(self._pet_service.list_asset_pet_annotations(normalized_id))
        snapshot = RecognitionAssetAnnotations(
            library_root=self._library_root,
            revision=revision,
            asset_id=normalized_id,
            faces=faces,
            pets=pets,
        )
        with self._lock:
            # A targeted invalidation removes this key; do not resurrect a
            # result that began before a global revision change.
            if revision == self._revision:
                self._annotation_cache[normalized_id] = snapshot
                return snapshot
        return self.load_asset_annotations(normalized_id)

    def load_identity_candidates(
        self,
        include_hidden: bool = False,
    ) -> tuple[RecognitionIdentityCandidate, ...]:
        """Load naming candidates lazily for rename/manual annotation UI."""

        include_hidden = bool(include_hidden)
        while True:
            with self._lock:
                revision = self._revision
                key = (include_hidden, revision)
                candidates = self._candidate_cache.get(key)
            if candidates is None:
                dashboard = self.load_dashboard(include_hidden=include_hidden)
                revision = dashboard.revision
                key = (dashboard.include_hidden, revision)
                with self._lock:
                    if revision != self._revision:
                        continue
                    candidates = self._candidate_cache.get(key)
                if candidates is None:
                    continue
            with self._lock:
                if revision != self._revision:
                    continue
                return candidates

    def invalidate(self, changed_asset_ids=None) -> int:
        with self._cache_changed:
            self._revision += 1
            self._dashboard_cache.clear()
            self._candidate_cache.clear()
            normalized_ids = {str(value) for value in (changed_asset_ids or ()) if str(value)}
            if normalized_ids:
                for asset_id in normalized_ids:
                    self._annotation_cache.pop(asset_id, None)
            else:
                self._annotation_cache.clear()
            self._cache_changed.notify_all()
            return self._revision

    def _read_dashboard(
        self,
        *,
        include_hidden: bool,
        revision: int,
    ) -> tuple[
        RecognitionDashboardSnapshot,
        tuple[RecognitionIdentityCandidate, ...],
    ]:
        # Pets are calculated once, then reused by mixed People/Pets groups.
        if self._asset_queries is not None and self._asset_queries.check_asset_presence(()).unknown:
            previous = self._last_dashboard.get(include_hidden)
            if previous is None:
                raise OSError("Library is unavailable")
            return replace(previous, revision=revision), self._candidates(
                list(previous.people), list(previous.pets)
            )
        all_pets, pending_pets = self._pet_service.load_dashboard(
            include_hidden=True, include_empty=True
        )
        pets = (
            list(all_pets)
            if include_hidden
            else [summary for summary in all_pets if not summary.is_hidden]
        )
        people, groups, pending_people = self._people_service.load_dashboard(
            include_hidden=include_hidden,
            pet_summaries=list(all_pets),
            include_empty=True,
        )
        snapshot = RecognitionDashboardSnapshot(
            library_root=self._library_root,
            revision=revision,
            include_hidden=include_hidden,
            people=tuple(row for row in people if row.asset_count > 0),
            groups=tuple(row for row in groups if row.asset_count > 0),
            pets=tuple(row for row in pets if row.asset_count > 0),
            pending_people=int(pending_people),
            pending_pets=int(pending_pets),
            identity_order=self._people_service.get_identity_card_order(),
        )
        return snapshot, self._candidates(people, pets)

    @staticmethod
    def _candidates(
        people: list[PersonSummary],
        pets: list[PetSummary],
    ) -> tuple[RecognitionIdentityCandidate, ...]:
        values = [
            RecognitionIdentityCandidate(
                identity_key=f"person:{summary.person_id}",
                name=summary.name.strip(),
                thumbnail_path=summary.thumbnail_path,
                count=int(summary.face_count or 0),
            )
            for summary in people
            if isinstance(summary.name, str) and summary.name.strip()
        ]
        values.extend(
            RecognitionIdentityCandidate(
                identity_key=f"pet:{summary.pet_id}",
                name=summary.name.strip(),
                thumbnail_path=summary.thumbnail_path,
                count=int(summary.detection_count or 0),
            )
            for summary in pets
            if isinstance(summary.name, str) and summary.name.strip()
        )
        return tuple(values)


__all__ = [
    "RecognitionAssetAnnotations",
    "RecognitionDashboardSnapshot",
    "RecognitionIdentityCandidate",
    "RecognitionOverlaySnapshot",
    "RecognitionQueryService",
]
