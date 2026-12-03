"""Thread-safe coordinator for realtime People snapshot updates."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from PySide6.QtCore import QCoreApplication, QObject, Qt, Signal, Slot

from iPhoto.application.ports import PeopleAssetRepositoryPort
from iPhoto.recognition.mutation_coordinator import (
    RecognitionMutationCoordinator,
    get_recognition_mutation_coordinator,
)
from iPhoto.utils.logging import get_logger
from iPhoto.utils.pathutils import ensure_work_dir

from .pipeline import DetectedAssetFaces
from .repository import FaceRepository, ManualFaceRecord, PeopleGroupRecord
from .scan_session import FaceScanSession
from .status import (
    FACE_STATUS_DONE,
    FACE_STATUS_FAILED,
    FACE_STATUS_PENDING,
    FACE_STATUS_RETRY,
    FACE_STATUS_SKIPPED,
    normalize_face_status,
)

LOGGER = get_logger()

_PEOPLE_JOURNAL_KINDS = {
    "people_asset_status",
    "people_scan_commit",
    "people_add_manual_face",
    "people_delete_face",
    "people_move_face",
    "people_move_face_new",
    "people_merge",
    "people_create_group",
    "people_delete_group",
    "people_rename",
}


class PeopleSnapshotCommittedError(RuntimeError):
    """Raised when the People snapshot is committed but follow-up bookkeeping fails."""


@dataclass(frozen=True)
class PeopleSnapshotEvent:
    library_root: Path
    revision: int
    operation_id: str | None = None
    event_id: str | None = None
    changed_asset_ids: tuple[str, ...] = ()
    changed_person_ids: tuple[str, ...] = ()
    changed_group_ids: tuple[str, ...] = ()
    person_redirects: dict[str, str] = field(default_factory=dict)
    group_redirects: dict[str, str | None] = field(default_factory=dict)


class PeopleIndexCoordinator(QObject):
    """Serialize People writes and publish committed snapshot revisions."""

    snapshotCommitted = Signal(object)
    # Internal signal used to marshal snapshot emission back onto the
    # coordinator's own (main) thread, even when _emit_snapshot() is called
    # from a background worker thread.
    _scheduleEmit = Signal(object)

    def __init__(
        self,
        library_root: Path,
        *,
        asset_repository: PeopleAssetRepositoryPort | None = None,
        mutation_coordinator: RecognitionMutationCoordinator | None = None,
    ) -> None:
        super().__init__()
        self._library_root = Path(library_root)
        self._asset_repository = asset_repository
        self._revision = 0
        self._shutdown_requested = False
        self._journal = mutation_coordinator or get_recognition_mutation_coordinator(
            self._library_root
        )
        self._owns_journal = mutation_coordinator is None
        self._journal.register_recovery_handler(
            _PEOPLE_JOURNAL_KINDS,
            self._recover_people_operation_locked,
        )
        self._recovery_error: Exception | None = None
        # QueuedConnection ensures _fire_snapshot() runs on the coordinator's
        # own thread regardless of which thread calls _emit_snapshot().
        self._scheduleEmit.connect(self._fire_snapshot, Qt.ConnectionType.QueuedConnection)
        try:
            with self._journal.try_mutation_scope() as acquired:
                if acquired:
                    head = self._journal.unfinished_head()
                    if head is not None and str(head.kind).endswith("_restore_projection"):
                        # The feature's background repository reader owns bulk replay.
                        return
                    repository = self._repository(prepare_restore=False)
                    repository.initialize()
                    if not self._journal.projections_ready():
                        return
                    if self._recover_operations_locked():
                        self._prune_runtime_commits_locked(repository)
        except Exception as exc:  # noqa: BLE001
            self._recovery_error = exc
            LOGGER.error(
                "People recognition recovery failed during bind for %s",
                self._library_root,
                exc_info=True,
            )

    @Slot(object)
    def _fire_snapshot(self, event: object) -> None:
        self.snapshotCommitted.emit(event)

    @property
    def library_root(self) -> Path:
        return self._library_root

    @property
    def recovery_pending(self) -> bool:
        return self._journal.recovery_pending

    def set_asset_repository(
        self,
        asset_repository: PeopleAssetRepositoryPort | None,
    ) -> None:
        """Bind the current library asset-index adapter."""

        with self._journal.execution_lock:
            self._asset_repository = asset_repository

    def mark_asset_status(self, asset_id: str, status: str) -> bool:
        if not asset_id or status not in {FACE_STATUS_RETRY, FACE_STATUS_SKIPPED}:
            return False
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested or self._asset_repository is None:
                return False
            payload = {"asset_id": asset_id, "status": status}
            operation_id = self._try_prepare_operation_locked("people_asset_status", payload)
            if operation_id is None:
                return False
            self._apply_asset_status(payload)
            self._journal.transition(operation_id, "finalized")
            return True

    def _apply_asset_status(self, payload) -> None:
        if self._asset_repository is None:
            raise RuntimeError("People asset status recovery requires an asset repository")
        asset_id = str(payload["asset_id"])
        self._repository().capture_restore_snapshot((), revoked_assets=(asset_id,))
        self._asset_repository.update_face_status(asset_id, str(payload["status"]))

    def submit_detected_batch(
        self,
        detected_results: Iterable[DetectedAssetFaces],
        *,
        distance_threshold: float,
        min_samples: int,
        is_cancelled: Callable[[], bool] | None = None,
        attempted_statuses: Mapping[str, str | None] | None = None,
    ) -> PeopleSnapshotEvent | None:
        detected_batch = list(detected_results)
        if not detected_batch:
            return None

        scope = (
            self._journal.try_mutation_scope()
            if is_cancelled is None
            else self._journal.wait_for_mutation_scope(
                is_cancelled=lambda: self._shutdown_requested or is_cancelled(),
            )
        )
        with scope as acquired:
            if not acquired or self._shutdown_requested:
                return None
            operation_id = self._try_prepare_operation_locked(
                "people_scan_commit",
                {"asset_ids": [result.asset_id for result in detected_batch]},
            )
            if operation_id is None:
                return None
            if is_cancelled is not None and is_cancelled():
                self._reject_operation_locked(operation_id, "scan_cancelled")
                return None
            if self._asset_repository is not None and (
                is_cancelled is not None or attempted_statuses is not None
            ):
                # Another owner may have completed these assets before releasing
                # the lease, including work just finalized by journal recovery.
                # Look up the scanned paths because identical copies share IDs.
                rows = self._asset_repository.get_rows_by_rels(
                    result.asset_rel for result in detected_batch
                )
                detected_batch = [
                    result for result in detected_batch
                    if (row := rows.get(result.asset_rel)) is not None
                    and row.get("id") == result.asset_id
                    and (status := normalize_face_status(row.get("face_status")))
                    in (None, FACE_STATUS_PENDING, FACE_STATUS_RETRY)
                    and (
                        not result.error or attempted_statuses is None
                        or (result.asset_rel in attempted_statuses
                            and status == attempted_statuses[result.asset_rel])
                    )
                ]
                if not detected_batch:
                    self._reject_operation_locked(operation_id, "no_pending_assets")
                    return None
            repository = self._repository()
            session = FaceScanSession()
            done_ids, retry_ids = session.stage_detection_results(detected_batch)
            failed_assets = {
                item.asset_id for item in detected_batch
                if item.error and attempted_statuses is not None
                and attempted_statuses.get(item.asset_rel) == FACE_STATUS_RETRY
            }
            unsuccessful_ids = dict.fromkeys(retry_ids)
            for asset_id in done_ids:
                unsuccessful_ids.pop(asset_id, None)
            failed_ids = [asset_id for asset_id in unsuccessful_ids if asset_id in failed_assets]
            retry_ids = [asset_id for asset_id in unsuccessful_ids if asset_id not in failed_assets]
            operation_payload = {
                "asset_ids": [result.asset_id for result in detected_batch],
                "done_asset_ids": list(done_ids),
                "retry_asset_ids": list(retry_ids),
                "failed_asset_ids": failed_ids,
            }
            self._journal.transition(
                operation_id,
                "applying",
                payload=operation_payload,
            )
            if not done_ids:
                # A failed attempt can retain old observations, but it revokes
                # their ability to short-circuit automatic recognition on return.
                repository.record_runtime_commit(operation_id, {
                    "operation_kind": "people_scan_status",
                    "changed_asset_ids": [*retry_ids, *failed_ids],
                    "revoked_asset_ids": [*retry_ids, *failed_ids],
                })
                repository.complete_runtime_state_sync(operation_id)
                self._mark_retry_asset_ids(retry_ids)
                self._mark_failed_asset_ids(failed_ids)
                self._reject_operation_locked(operation_id, "no_committable_faces")
                return None

            previous_faces = repository.get_all_faces()
            previous_persons = repository.get_all_person_records()
            clustered_faces, persons = session.build_runtime_snapshot(
                repository,
                distance_threshold=distance_threshold,
                min_samples=min_samples,
                existing_faces=previous_faces,
            )
            session.commit(
                repository,
                distance_threshold=distance_threshold,
                min_samples=min_samples,
                previous_faces=previous_faces,
                previous_persons=previous_persons,
                clustered_faces=clustered_faces,
                persons=persons,
                operation_id=operation_id,
                revoked_asset_ids=(*retry_ids, *failed_ids),
            )
            try:
                self._mark_retry_asset_ids(retry_ids)
                self._mark_failed_asset_ids(failed_ids)
                self._mark_done_asset_ids(done_ids)
                event = self._dispatch_runtime_commit_locked(
                    operation_id,
                    repository.get_runtime_commit(operation_id),
                    status_changed_ids=(*retry_ids, *failed_ids),
                )
            except Exception as exc:
                LOGGER.error(
                    "People snapshot committed for %s, but bookkeeping failed: %s",
                    self._library_root,
                    exc,
                    exc_info=True,
                )
                raise PeopleSnapshotCommittedError(
                    "Face scan committed, but updating scan bookkeeping failed."
                ) from exc
            self._prune_runtime_commits_locked(repository)
            return event

    def rename_person(self, person_id: str, name_or_none: str | None) -> PeopleSnapshotEvent | None:
        if not person_id:
            return None
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested:
                return None
            repository = self._repository()
            operation_id = self._try_prepare_operation_locked(
                "people_rename",
                {"person_id": person_id, "name": name_or_none},
            )
            if operation_id is None:
                return None
            if not repository.rename_person(
                person_id,
                name_or_none,
                operation_id=operation_id,
            ):
                self._reject_operation_locked(operation_id, "unknown_person_id")
                return None
            event = self._emit_snapshot(
                operation_id=operation_id,
                changed_asset_ids=tuple(repository.get_asset_ids_by_person(person_id)),
                changed_person_ids=(person_id,),
                dispatch=False,
            )
            self._finish_operation_locked(operation_id, event)
            return event

    def set_person_cover(self, person_id: str, face_id: str) -> bool:
        if not person_id or not face_id:
            return False
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested or not self._recover_operations_locked():
                return False
            repository = self._repository()
            changed = repository.set_person_cover(person_id, face_id)
            if changed:
                self._emit_snapshot(
                    changed_asset_ids=tuple(repository.get_asset_ids_by_person(person_id)),
                    changed_person_ids=(person_id,),
                )
            return changed

    def set_person_hidden(self, person_id: str, hidden: bool) -> bool:
        """Apply a single-DB hidden mutation behind global recovery admission."""

        if not person_id:
            return False
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested or not self._recover_operations_locked():
                return False
            repository = self._repository()
            changed = repository.set_person_hidden(person_id, hidden)
            if changed:
                self._emit_snapshot(
                    changed_asset_ids=tuple(repository.get_asset_ids_by_person(person_id)),
                    changed_person_ids=(person_id,),
                )
            return changed

    def add_manual_face(
        self,
        face: ManualFaceRecord,
        *,
        person_name: str | None = None,
    ) -> PeopleSnapshotEvent | None:
        """Persist a user-created annotation without feeding it into AI clustering.

        Manual faces deliberately use ``ManualFaceRecord`` instead of ``FaceRecord``:
        they have no embedding, no face key, and must not rebuild the automatic
        runtime snapshot. The state repository owns their profile/cover bookkeeping;
        this coordinator only serializes the write and emits the UI refresh event.
        """

        if not face.face_id or not face.asset_id or not face.person_id:
            return None
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested:
                return None
            repository = self._repository()
            operation_id = self._try_prepare_operation_locked(
                "people_add_manual_face",
                {
                    "face_id": face.face_id,
                    "asset_id": face.asset_id,
                    "person_id": face.person_id,
                },
            )
            if operation_id is None:
                return None
            state_repository = repository.state_repository
            if state_repository is None:
                self._reject_operation_locked(operation_id, "missing_state_repository")
                return None

            try:
                repository.add_manual_face(
                    face,
                    person_name=person_name,
                    operation_id=operation_id,
                )
            except Exception:
                # The runtime marker owns forward recovery. Keep both the
                # journal entry and thumbnail intact for the retry path.
                raise
            changed_group_ids = tuple(
                group.group_id
                for group in state_repository.list_groups()
                if face.person_id in group.member_person_ids
            )
            event = self._emit_snapshot(
                operation_id=operation_id,
                changed_asset_ids=(face.asset_id,),
                changed_person_ids=(str(face.person_id),),
                changed_group_ids=changed_group_ids,
                dispatch=False,
            )
            self._finish_operation_locked(operation_id, event)
            return event

    def delete_face(self, face_id: str) -> PeopleSnapshotEvent | None:
        if not face_id:
            return None
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested:
                return None
            repository = self._repository()
            operation_id = self._try_prepare_operation_locked(
                "people_delete_face",
                {"face_id": face_id},
            )
            if operation_id is None:
                return None
            result = repository.delete_face(face_id, operation_id=operation_id)
            if result is None:
                self._reject_operation_locked(operation_id, "unknown_face_id")
                return None
            event = self._emit_snapshot(
                operation_id=operation_id,
                changed_asset_ids=result.changed_asset_ids,
                changed_person_ids=result.changed_person_ids,
                changed_group_ids=result.changed_group_ids,
                person_redirects=result.person_redirects,
                group_redirects=result.group_redirects,
                dispatch=False,
            )
            self._finish_operation_locked(operation_id, event)
            return event

    def move_face_to_person(
        self,
        face_id: str,
        target_person_id: str,
    ) -> PeopleSnapshotEvent | None:
        if not face_id or not target_person_id:
            return None
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested:
                return None
            repository = self._repository()
            operation_id = self._try_prepare_operation_locked(
                "people_move_face",
                {"face_id": face_id, "target_person_id": target_person_id},
            )
            if operation_id is None:
                return None
            result = repository.move_face_to_person(
                face_id,
                target_person_id,
                operation_id=operation_id,
            )
            if result is None:
                self._reject_operation_locked(operation_id, "move_rejected")
                return None
            event = self._emit_snapshot(
                operation_id=operation_id,
                changed_asset_ids=result.changed_asset_ids,
                changed_person_ids=result.changed_person_ids,
                changed_group_ids=result.changed_group_ids,
                person_redirects=result.person_redirects,
                group_redirects=result.group_redirects,
                dispatch=False,
            )
            self._finish_operation_locked(operation_id, event)
            return event

    def move_face_to_new_person(
        self,
        face_id: str,
        new_person_id: str,
        new_name: str,
    ) -> PeopleSnapshotEvent | None:
        if not face_id or not new_person_id:
            return None
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested:
                return None
            repository = self._repository()
            operation_id = self._try_prepare_operation_locked(
                "people_move_face_new",
                {
                    "face_id": face_id,
                    "new_person_id": new_person_id,
                    "new_name": new_name,
                },
            )
            if operation_id is None:
                return None
            result = repository.move_face_to_new_person(
                face_id,
                new_person_id,
                new_name,
                operation_id=operation_id,
            )
            if result is None:
                self._reject_operation_locked(operation_id, "move_new_rejected")
                return None
            event = self._emit_snapshot(
                operation_id=operation_id,
                changed_asset_ids=result.changed_asset_ids,
                changed_person_ids=result.changed_person_ids,
                changed_group_ids=result.changed_group_ids,
                person_redirects=result.person_redirects,
                group_redirects=result.group_redirects,
                dispatch=False,
            )
            self._finish_operation_locked(operation_id, event)
            return event

    def set_person_order(self, person_ids: Iterable[str]) -> PeopleSnapshotEvent | None:
        ordered_ids = tuple(str(person_id) for person_id in person_ids if person_id)
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested or not self._recover_operations_locked():
                return None
            repository = self._repository()
            repository.set_person_order(ordered_ids)
            if not ordered_ids:
                return None
            return self._emit_snapshot(changed_person_ids=ordered_ids)

    def set_identity_card_order(self, identity_keys: tuple[str, ...]) -> tuple[str, ...] | None:
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested or not self._recover_operations_locked():
                return None
            state = self._repository().state_repository
            if state is None:
                return None
            order = state.set_identity_card_order(identity_keys)
            self._emit_snapshot()
            return order

    def set_group_order(self, group_ids: Iterable[str]) -> PeopleSnapshotEvent | None:
        ordered_ids = tuple(str(group_id) for group_id in group_ids if group_id)
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested or not self._recover_operations_locked():
                return None
            repository = self._repository()
            repository.set_group_order(ordered_ids)
            if not ordered_ids:
                return None
            return self._emit_snapshot(changed_group_ids=ordered_ids)

    def merge_persons(
        self,
        source_person_id: str,
        target_person_id: str,
    ) -> bool:
        if not source_person_id or not target_person_id:
            return False
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested:
                return False
            repository = self._repository()
            operation_id = self._try_prepare_operation_locked(
                "people_merge",
                {
                    "source_person_id": source_person_id,
                    "target_person_id": target_person_id,
                },
            )
            if operation_id is None:
                return False
            merged, group_redirects = repository.merge_persons_with_redirects(
                source_person_id,
                target_person_id,
                operation_id=operation_id,
            )
            if not merged:
                self._reject_operation_locked(operation_id, "merge_rejected")
                return False
            affected_group_ids = tuple(
                group_id
                for group_id in set(group_redirects.values()) | set(group_redirects.keys())
                if group_id
            )
            event = self._emit_snapshot(
                operation_id=operation_id,
                changed_asset_ids=tuple(repository.get_asset_ids_by_person(target_person_id)),
                changed_person_ids=(source_person_id, target_person_id),
                changed_group_ids=affected_group_ids,
                person_redirects={source_person_id: target_person_id},
                group_redirects=group_redirects,
                dispatch=False,
            )
            self._finish_operation_locked(operation_id, event)
            return True

    def create_group(
        self,
        member_person_ids: Iterable[str],
    ) -> PeopleGroupRecord | None:
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested:
                return None
            repository = self._repository()
            normalized_members = tuple(
                member.key if hasattr(member, "key") else str(member)
                for member in member_person_ids
                if member
            )
            operation_id = self._try_prepare_operation_locked(
                "people_create_group",
                {"members": list(normalized_members)},
            )
            if operation_id is None:
                return None
            group = repository.create_group(
                normalized_members,
                operation_id=operation_id,
            )
            if group is not None:
                event = self._emit_snapshot(
                    operation_id=operation_id,
                    changed_asset_ids=tuple(
                        repository.get_common_asset_ids_for_group(group.group_id)
                    ),
                    changed_person_ids=tuple(group.member_person_ids),
                    changed_group_ids=(group.group_id,),
                    dispatch=False,
                )
                self._finish_operation_locked(operation_id, event)
            else:
                self._reject_operation_locked(operation_id, "group_create_rejected")
            return group

    def set_group_cover(self, group_id: str, asset_id: str) -> bool:
        if not group_id or not asset_id:
            return False
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested or not self._recover_operations_locked():
                return False
            repository = self._repository()
            changed = repository.set_group_cover_asset(group_id, asset_id)
            if changed:
                self._emit_snapshot(
                    changed_asset_ids=(asset_id,),
                    changed_group_ids=(group_id,),
                )
            return changed

    def delete_group(self, group_id: str) -> bool:
        if not group_id:
            return False
        with self._journal.try_mutation_scope() as acquired:
            if not acquired or self._shutdown_requested:
                return False
            repository = self._repository()
            operation_id = self._try_prepare_operation_locked(
                "people_delete_group",
                {"group_id": group_id},
            )
            if operation_id is None:
                return False
            deleted, group, asset_ids = repository.delete_group(
                group_id,
                operation_id=operation_id,
            )
            if not deleted or group is None:
                self._reject_operation_locked(operation_id, "group_delete_rejected")
                return False
            event = self._emit_snapshot(
                operation_id=operation_id,
                changed_asset_ids=tuple(asset_ids),
                changed_person_ids=tuple(group.member_person_ids),
                changed_group_ids=(group_id,),
                group_redirects={group_id: None},
                dispatch=False,
            )
            self._finish_operation_locked(operation_id, event)
            return True

    def _repository(self, *, prepare_restore: bool = True) -> FaceRepository:
        faces_root = ensure_work_dir(self._library_root) / "faces"
        return FaceRepository(
            faces_root / "face_index.db",
            faces_root / "face_state.db",
            mutation_coordinator=self._journal,
            prepare_restore=prepare_restore,
            is_cancelled=lambda: self._shutdown_requested,
        )

    def begin_shutdown(self) -> None:
        self._shutdown_requested = True
        with self._journal.execution_lock:
            self._shutdown_requested = True

    def resume(self) -> None:
        with self._journal.execution_lock:
            self._shutdown_requested = False

    def close(self) -> None:
        """Permanently release resources owned by this coordinator."""

        self.begin_shutdown()
        if self._owns_journal:
            self._journal.close()

    def _emit_snapshot(
        self,
        *,
        operation_id: str | None = None,
        changed_asset_ids: tuple[str, ...] = (),
        changed_person_ids: tuple[str, ...] = (),
        changed_group_ids: tuple[str, ...] = (),
        person_redirects: dict[str, str] | None = None,
        group_redirects: dict[str, str | None] | None = None,
        dispatch: bool = True,
    ) -> PeopleSnapshotEvent:
        self._revision += 1
        event = PeopleSnapshotEvent(
            library_root=self._library_root,
            revision=self._revision,
            operation_id=operation_id,
            event_id=operation_id,
            changed_asset_ids=tuple(dict.fromkeys(changed_asset_ids)),
            changed_person_ids=tuple(dict.fromkeys(changed_person_ids)),
            changed_group_ids=tuple(dict.fromkeys(changed_group_ids)),
            person_redirects=dict(person_redirects or {}),
            group_redirects=dict(group_redirects or {}),
        )
        if dispatch:
            self._scheduleEmit.emit(event)
        return event

    def _try_prepare_operation_locked(
        self,
        kind: str,
        payload: dict[str, object],
    ) -> str | None:
        if not self._recover_operations_locked():
            self._recovery_error = RuntimeError(
                "Another recognition operation must finish before People can continue."
            )
            return None
        operation_id = self._journal.try_prepare(kind, payload)
        if operation_id is None:
            self._recovery_error = RuntimeError(
                "Another recognition operation must finish before People can continue."
            )
            return None
        self._recovery_error = None
        return operation_id

    def _recover_operations_locked(self) -> bool:
        recovered = self._journal.recover_pending()
        self._recovery_error = self._journal.recovery_error
        return recovered

    def _recover_people_operation_locked(self, operation) -> bool:
        if operation.kind not in _PEOPLE_JOURNAL_KINDS:
            return False
        if operation.kind == "people_asset_status":
            self._apply_asset_status(operation.payload)
            self._journal.transition(operation.operation_id, "finalized")
            return True
        repository = self._repository()
        runtime_commit = repository.get_runtime_commit(operation.operation_id)
        if runtime_commit is not None:
            runtime_commit = repository.complete_runtime_state_sync(operation.operation_id)
            if runtime_commit is None:
                raise RuntimeError(
                    f"Missing People runtime commit during recovery: {operation.operation_id}"
                )
        status_changed_ids: tuple[str, ...] = ()
        if operation.kind == "people_scan_commit":
            retry_ids = [str(value) for value in operation.payload.get("retry_asset_ids", ()) if value]
            failed_ids = [str(value) for value in operation.payload.get("failed_asset_ids", ()) if value]
            self._mark_retry_asset_ids(retry_ids)
            self._mark_failed_asset_ids(failed_ids)
            status_changed_ids = (*retry_ids, *failed_ids)
        if runtime_commit is None:
            if operation.kind == "people_scan_commit":
                self._mark_asset_ids_with_status(
                    list(operation.payload.get("done_asset_ids", ())), FACE_STATUS_PENDING,
                )
            self._journal.transition(
                operation.operation_id,
                "finalized",
                payload=operation.payload,
                error="superseded_before_runtime_commit",
            )
            return True
        if operation.kind == "people_scan_commit":
            self._mark_done_asset_ids(
                [str(value) for value in operation.payload.get("done_asset_ids", ()) if value]
            )
            if not runtime_commit.get("scan_changes_complete"):
                # Old scan markers recorded only the batch and cannot replay
                # an exact delta. Refresh the current snapshot as well.
                faces = repository.get_all_faces()
                runtime_commit["changed_asset_ids"] = (
                    *runtime_commit.get("changed_asset_ids", ()),
                    *(face.asset_id for face in faces if face.asset_id),
                )
                runtime_commit["changed_person_ids"] = (
                    *runtime_commit.get("changed_person_ids", ()),
                    *(face.person_id for face in faces if face.person_id),
                )
        self._dispatch_runtime_commit_locked(
            operation.operation_id, runtime_commit, status_changed_ids=status_changed_ids,
        )
        return True

    def _dispatch_runtime_commit_locked(
        self,
        operation_id: str,
        runtime_commit: dict[str, object] | None,
        *,
        status_changed_ids: Iterable[str] = (),
    ) -> PeopleSnapshotEvent:
        if runtime_commit is None:
            raise RuntimeError(f"Missing People runtime commit: {operation_id}")
        event = self._emit_snapshot(
            operation_id=operation_id,
            changed_asset_ids=(*runtime_commit.get("changed_asset_ids", ()), *status_changed_ids),
            changed_person_ids=tuple(runtime_commit.get("changed_person_ids", ())),
            changed_group_ids=tuple(runtime_commit.get("changed_group_ids", ())),
            person_redirects=dict(runtime_commit.get("person_redirects", {})),
            group_redirects=dict(runtime_commit.get("group_redirects", {})),
            dispatch=False,
        )
        self._dispatch_operation_locked(operation_id, event)
        return event

    def _finish_operation_locked(
        self,
        operation_id: str,
        event: PeopleSnapshotEvent,
    ) -> None:
        repository = self._repository()
        repository.complete_runtime_state_sync(operation_id)
        self._dispatch_operation_locked(operation_id, event)
        self._prune_runtime_commits_locked(repository)

    def _dispatch_operation_locked(self, operation_id: str, event: PeopleSnapshotEvent) -> None:
        self._journal.commit_and_dispatch(
            operation_id,
            {
                "changed_asset_ids": list(event.changed_asset_ids),
                "changed_person_ids": list(event.changed_person_ids),
                "changed_group_ids": list(event.changed_group_ids),
                "person_redirects": event.person_redirects,
                "group_redirects": event.group_redirects,
            },
            lambda: self._scheduleEmit.emit(event),
        )

    def _prune_runtime_commits_locked(self, repository: FaceRepository | None = None) -> None:
        """Trim finalized markers on a best-effort basis under the mutation lease."""

        try:
            if self._journal.unfinished_head() is None:
                (repository or self._repository()).prune_synced_runtime_commits()
        except (sqlite3.Error, OSError):
            LOGGER.warning(
                "Could not prune finalized People runtime commits for %s",
                self._library_root,
                exc_info=True,
            )

    def _reject_operation_locked(self, operation_id: str, error: str) -> None:
        self._journal.transition(operation_id, "finalized", error=error)

    def _mark_done_asset_ids(self, done_ids: list[str]) -> None:
        self._mark_asset_ids_with_status(done_ids, FACE_STATUS_DONE)

    def _mark_retry_asset_ids(self, retry_ids: list[str]) -> None:
        self._mark_asset_ids_with_status(
            retry_ids, FACE_STATUS_RETRY, expected_statuses=(None, FACE_STATUS_PENDING),
        )

    def _mark_failed_asset_ids(self, failed_ids: list[str]) -> None:
        self._mark_asset_ids_with_status(
            failed_ids, FACE_STATUS_FAILED, expected_statuses=(FACE_STATUS_RETRY,),
        )

    def _mark_asset_ids_with_status(
        self, asset_ids: list[str], status: str, *,
        expected_statuses: tuple[str | None, ...] | None = None,
    ) -> None:
        if not asset_ids:
            return
        store = self._asset_repository
        if store is None:
            return
        last_error: Exception | None = None
        for attempt in range(3):
            try:
                if expected_statuses is None:
                    store.update_face_statuses(asset_ids, status)
                else:
                    store.update_face_statuses(asset_ids, status, expected_statuses=expected_statuses)
                return
            except Exception as exc:
                last_error = exc
                if attempt == 2:
                    break
                time.sleep(0.05 * (attempt + 1))
        if last_error is not None:
            raise last_error


def get_people_index_coordinator(
    library_root: Path,
    *,
    asset_repository: PeopleAssetRepositoryPort | None = None,
    mutation_coordinator: RecognitionMutationCoordinator | None = None,
) -> PeopleIndexCoordinator:
    coordinator = PeopleIndexCoordinator(
        Path(library_root).resolve(),
        asset_repository=asset_repository,
        mutation_coordinator=mutation_coordinator,
    )
    app = QCoreApplication.instance()
    if app is not None:
        coordinator.moveToThread(app.thread())
    return coordinator


def reset_people_index_coordinators() -> None:
    """Compatibility no-op; coordinators are session-owned."""


__all__ = [
    "PeopleIndexCoordinator",
    "PeopleSnapshotCommittedError",
    "PeopleSnapshotEvent",
    "get_people_index_coordinator",
    "reset_people_index_coordinators",
]
