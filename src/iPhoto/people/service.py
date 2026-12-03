"""Library-bound helpers for People data and paths."""

from __future__ import annotations

import uuid
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING

from iPhoto.application.ports import PeopleAssetRepositoryPort
from iPhoto.domain.models.query import AssetQuery
from iPhoto.pets.records import PetSummary
from iPhoto.pets.repository import PetRepository
from iPhoto.pets.state_repository import PetStateRepository
from iPhoto.recognition.assignment_recovery import (
    apply_detection_assignment_with_group_refresh,
)
from iPhoto.recognition.promotion import VISIBLE_PROMOTION_STATES
from iPhoto.utils.pathutils import (
    LibraryAssetPathError,
    ensure_work_dir,
    resolve_library_asset_path,
)

from .manual_faces import ManualFaceValidationError, build_manual_face_record
from .repository import (
    AssetFaceAnnotation,
    FaceRepository,
    IdentityGroupMember,
    PeopleGroupRecord,
    PeopleGroupSummary,
    PersonSummary,
)
from .model_paths import default_face_model_dir
from .state_repository import FaceStateRepository
from .status import FACE_STATUS_RETRY, FACE_STATUS_SKIPPED, normalize_face_status

if TYPE_CHECKING:
    from iPhoto.recognition.mutation_coordinator import RecognitionMutationCoordinator

    from .index_coordinator import PeopleIndexCoordinator


@dataclass(frozen=True)
class FaceLibraryPaths:
    root_dir: Path
    index_db_path: Path
    state_db_path: Path
    thumbnail_dir: Path
    model_dir: Path


@dataclass(frozen=True)
class ManualFaceAddResult:
    asset_id: str
    face_id: str
    person_id: str
    created_new_person: bool


@dataclass(frozen=True)
class IdentityMergeResult:
    merged: bool
    source_kind: str
    source_id: str
    target_kind: str
    target_id: str
    group_redirects: dict[str, str | None]


def shared_face_model_dir() -> Path:
    """Return the shared cache directory for downloaded face models."""
    return default_face_model_dir()


def face_library_paths(library_root: Path) -> FaceLibraryPaths:
    root_dir = ensure_work_dir(library_root) / "faces"
    return FaceLibraryPaths(
        root_dir=root_dir,
        index_db_path=root_dir / "face_index.db",
        state_db_path=root_dir / "face_state.db",
        thumbnail_dir=root_dir / "thumbnails",
        model_dir=shared_face_model_dir(),
    )


class PeopleService:
    def __init__(
        self,
        library_root: Path | None = None,
        *,
        asset_repository: PeopleAssetRepositoryPort | None = None,
        coordinator: PeopleIndexCoordinator | None = None,
        mutation_coordinator: RecognitionMutationCoordinator | None = None,
    ) -> None:
        self._library_root = library_root
        self._asset_repository = asset_repository
        self._coordinator = coordinator
        self._mutation_coordinator = mutation_coordinator
        self._owns_mutation_coordinator = False
        self._shutdown = False
        self._repository: FaceRepository | None = None
        if self._mutation_coordinator is not None:
            self._mutation_coordinator.register_recovery_handler(
                {"recognition_detection_assignment"},
                self._recover_assignment_operation,
            )

    def _recover_assignment_operation(self, operation) -> bool:
        if self._library_root is None or operation.kind != "recognition_detection_assignment":
            return False
        changed = apply_detection_assignment_with_group_refresh(
            self._library_root,
            operation.payload,
        )
        coordinator = self._mutation_coordinator
        if coordinator is None:
            return False
        if changed:
            coordinator.commit_and_dispatch(
                operation.operation_id,
                {"kind": operation.kind, **operation.payload},
                lambda: None,
            )
        else:
            coordinator.transition(
                operation.operation_id,
                "finalized",
                error="assignment_recovery_rejected",
            )
        return True

    def set_library_root(self, library_root: Path | None) -> None:
        if self._library_root == library_root and not self._shutdown:
            return
        self.shutdown()
        self._shutdown = False
        self._library_root = library_root
        self._asset_repository = None
        self._coordinator = None
        self._mutation_coordinator = None
        self._repository = None

    def begin_shutdown(self) -> None:
        self._shutdown = True

    def shutdown(self) -> None:
        self.begin_shutdown()
        coordinator = self._coordinator
        if coordinator is not None:
            coordinator.close()
        if self._owns_mutation_coordinator and self._mutation_coordinator is not None:
            self._mutation_coordinator.close()
        self._coordinator = None
        self._mutation_coordinator = None
        self._owns_mutation_coordinator = False

    def library_root(self) -> Path | None:
        return self._library_root

    def is_bound(self) -> bool:
        return self._library_root is not None

    @property
    def asset_repository(self) -> PeopleAssetRepositoryPort | None:
        return self._asset_repository

    @property
    def coordinator(self) -> PeopleIndexCoordinator | None:
        if self._shutdown:
            return None
        if self._coordinator is not None:
            return self._coordinator
        if self._library_root is None:
            return None
        from .index_coordinator import PeopleIndexCoordinator

        self._coordinator = PeopleIndexCoordinator(
            self._library_root,
            asset_repository=self._asset_repository,
            mutation_coordinator=self._ensure_mutation_coordinator(),
        )
        return self._coordinator

    def _ensure_mutation_coordinator(self) -> RecognitionMutationCoordinator:
        if self._shutdown:
            raise RuntimeError("People service is shut down.")
        if self._mutation_coordinator is None:
            from iPhoto.recognition.mutation_coordinator import (
                RecognitionMutationCoordinator,
            )

            if self._library_root is None:
                raise RuntimeError("People service is not bound to a library.")
            self._mutation_coordinator = RecognitionMutationCoordinator(self._library_root)
            self._owns_mutation_coordinator = True
        return self._mutation_coordinator

    def paths(self) -> FaceLibraryPaths | None:
        if self._library_root is None:
            return None
        return face_library_paths(self._library_root)

    def repository(self) -> FaceRepository | None:
        if self._repository is not None:
            return self._repository
        paths = self.paths()
        if paths is None:
            return None
        coordinator = self._ensure_mutation_coordinator()
        self._repository = FaceRepository(
            paths.index_db_path, paths.state_db_path,
            mutation_coordinator=coordinator,
            is_cancelled=lambda: self._shutdown or self._mutation_coordinator is not coordinator,
        )
        return self._repository

    def list_clusters(
        self,
        *,
        include_hidden: bool = False,
        include_candidates: bool = False,
    ) -> list[PersonSummary]:
        repository = self.repository()
        if repository is None:
            return []
        redirected_people = self._redirected_source_ids("person")
        summaries = [
            summary
            for summary in repository.get_person_summaries(include_hidden=include_hidden)
            if summary.person_id not in redirected_people
            and (
                include_candidates
                or summary.promotion_state in VISIBLE_PROMOTION_STATES
            )
        ]
        return self._with_valid_person_asset_counts(
            summaries,
            repository,
        )

    def list_groups(
        self,
        *,
        repository: FaceRepository | None = None,
        summaries: list[PersonSummary] | None = None,
        pet_summaries: list[PetSummary] | None = None,
    ) -> list[PeopleGroupSummary]:
        if self._library_root is None:
            return []
        repository = repository or self.repository()
        if repository is None:
            return []
        if summaries is None:
            summary_list = self._with_valid_person_asset_counts(
                repository.get_person_summaries(),
                repository,
            )
        else:
            summary_list = summaries
        summaries_by_id = {summary.person_id: summary for summary in summary_list}
        pet_summary_list = self._list_pet_summaries() if pet_summaries is None else pet_summaries
        pet_summaries_by_id = {summary.pet_id: summary for summary in pet_summary_list}
        return self._build_group_summaries(
            repository,
            repository.list_groups(),
            summaries_by_id,
            pet_summaries_by_id,
        )

    def get_group_summary(self, group_id: str) -> PeopleGroupSummary | None:
        if self._library_root is None or not group_id:
            return None
        repository = self.repository()
        if repository is None:
            return None
        group = repository.get_group(group_id)
        if group is None:
            return None
        summaries = self._with_valid_person_asset_counts(
            repository.get_person_summaries(),
            repository,
        )
        summaries_by_id = {summary.person_id: summary for summary in summaries}
        pet_summaries_by_id = {summary.pet_id: summary for summary in self._list_pet_summaries()}
        return self._build_group_summary(repository, group, summaries_by_id, pet_summaries_by_id)

    def load_dashboard(
        self,
        *,
        include_hidden: bool = False,
        pet_summaries: list[PetSummary] | None = None,
        include_empty: bool = False,
    ) -> tuple[list[PersonSummary], list[PeopleGroupSummary], int]:
        repository = self.repository()
        if repository is None:
            return [], [], 0
        redirected_people = self._redirected_source_ids("person")
        summaries = self._with_valid_person_asset_counts(
            [
                summary
                for summary in repository.get_person_summaries(include_hidden=include_hidden)
                if summary.person_id not in redirected_people
                and summary.promotion_state in VISIBLE_PROMOTION_STATES
            ],
            repository,
        )
        groups = self.list_groups(
            repository=repository,
            summaries=summaries,
            pet_summaries=pet_summaries,
        )
        counts = self.face_status_counts()
        pending = counts.get("pending", 0) + counts.get("retry", 0)
        return (
            summaries
            if include_empty
            else [summary for summary in summaries if summary.asset_count > 0],
            groups if include_empty else [group for group in groups if group.asset_count > 0],
            pending,
        )

    def create_group(
        self,
        member_person_ids: list[str] | tuple[str, ...],
    ) -> PeopleGroupSummary | None:
        repository = self.repository()
        if repository is None or self._library_root is None:
            return None
        summaries_by_id = {
            summary.person_id: summary
            for summary in self.list_clusters(include_candidates=True)
        }
        pet_summaries_by_id = {
            summary.pet_id: summary
            for summary in self._list_pet_summaries(include_candidates=True)
        }
        valid_member_ids = _ordered_valid_identity_members(
            member_person_ids,
            summaries_by_id,
            pet_summaries_by_id,
        )
        if len(valid_member_ids) < 2:
            return None
        coordinator = self.coordinator
        if coordinator is None:
            return None
        group = coordinator.create_group(valid_member_ids)
        if group is None:
            return None
        for member in group.member_entities:
            if member.kind == "person" and repository.state_repository is not None:
                repository.state_repository.confirm_person(member.entity_id)
            elif member.kind == "pet":
                pet_root = ensure_work_dir(self._library_root) / "pets"
                PetStateRepository(pet_root / "pet_state.db").confirm_pet(member.entity_id)
        summaries_by_id = {
            summary.person_id: summary
            for summary in self.list_clusters(include_candidates=True)
        }
        pet_summaries_by_id = {
            summary.pet_id: summary
            for summary in self._list_pet_summaries(include_candidates=True)
        }
        return self._build_group_summary(repository, group, summaries_by_id, pet_summaries_by_id)

    def rename_cluster(self, person_id: str, new_name: str | None) -> bool:
        if self._library_root is None:
            return False
        coordinator = self.coordinator
        return bool(coordinator and coordinator.rename_person(person_id, new_name) is not None)

    def pin_block_reason(self, person_id: str) -> str | None:
        """Return a human-readable reason why *person_id* cannot be pinned."""

        repository = self.repository()
        if repository is None or not person_id:
            return None

        block_reason = getattr(repository, "pin_block_reason", None)
        if callable(block_reason):
            reason = block_reason(person_id)
            if isinstance(reason, str):
                normalized = reason.strip()
                if normalized:
                    return normalized

        is_hidden = getattr(repository, "is_person_hidden", None)
        if callable(is_hidden) and bool(is_hidden(person_id)):
            return "This person can't be pinned while hidden."

        return None

    def set_cluster_cover(self, person_id: str, face_id: str) -> bool:
        if self._library_root is None:
            return False
        coordinator = self.coordinator
        return bool(coordinator and coordinator.set_person_cover(person_id, face_id))

    def set_group_cover(self, group_id: str, asset_id: str) -> bool:
        if self._library_root is None:
            return False
        coordinator = self.coordinator
        return bool(coordinator and coordinator.set_group_cover(group_id, asset_id))

    def resolve_cluster_cover_face(self, person_id: str, asset_id: str) -> str | None:
        if not person_id or not asset_id:
            return None
        for annotation in self.list_asset_face_annotations(asset_id):
            if annotation.person_id == person_id and annotation.face_id:
                return annotation.face_id
        return None

    def resolve_group_cover_asset(self, group_id: str, asset_id: str) -> str | None:
        if not group_id or not asset_id:
            return None
        return asset_id if asset_id in self.group_asset_ids(group_id) else None

    def delete_group(self, group_id: str) -> bool:
        if self._library_root is None:
            return False
        coordinator = self.coordinator
        return bool(coordinator and coordinator.delete_group(group_id))

    def set_cluster_order(
        self,
        person_ids: list[str] | tuple[str, ...],
    ) -> None:
        if self._library_root is None:
            return
        coordinator = self.coordinator
        if coordinator is not None:
            coordinator.set_person_order(person_ids)

    def get_identity_card_order(self) -> tuple[str, ...]:
        """Read the saved dashboard order for both identity kinds."""
        repository = self.repository()
        state = repository.state_repository if repository is not None else None
        return state.get_identity_card_order() if state is not None else ()

    def set_identity_card_order(self, identity_keys: tuple[str, ...]) -> tuple[str, ...] | None:
        """Save the submitted order and return the full persisted order."""
        coordinator = self.coordinator
        if coordinator is None:
            return None
        return coordinator.set_identity_card_order(identity_keys)

    def set_group_order(
        self,
        group_ids: list[str] | tuple[str, ...],
    ) -> None:
        if self._library_root is None:
            return
        coordinator = self.coordinator
        if coordinator is not None:
            coordinator.set_group_order(group_ids)

    def set_cluster_hidden(self, person_id: str, hidden: bool) -> bool:
        if self._library_root is None:
            return False
        coordinator = self.coordinator
        return bool(coordinator and coordinator.set_person_hidden(person_id, hidden))

    def is_cluster_hidden(self, person_id: str) -> bool:
        repository = self.repository()
        if repository is None:
            return False
        return repository.is_person_hidden(person_id)

    def merge_clusters(self, source_person_id: str, target_person_id: str) -> bool:
        if self._library_root is None:
            return False
        coordinator = self.coordinator
        return bool(
            coordinator
            and coordinator.merge_persons(
                source_person_id,
                target_person_id,
            )
        )

    def recognition_mutation_pending(self) -> bool:
        coordinator = self.coordinator
        return bool(coordinator and coordinator.recovery_pending)

    def recognition_availability_scope(self):
        """Share the library lease and completeness proof with composed queries."""
        return self._ensure_mutation_coordinator().projection_read_scope()

    def prepare_projection_read(self) -> None:
        repository = self.repository()
        if repository is not None:
            repository.initialize()

    def merge_identities(
        self, source_identity: str, target_identity: str
    ) -> IdentityMergeResult | None:
        if self._library_root is None:
            return None
        journal = self._ensure_mutation_coordinator()
        with journal.try_mutation_scope() as acquired:
            if not acquired or not journal.projections_ready():
                return None
            pending = journal.unfinished_head()
            if pending is not None and str(pending.kind).endswith("_restore_projection"):
                return None
            return self._merge_identities_locked(source_identity, target_identity)

    def _merge_identities_locked(
        self, source_identity: str, target_identity: str
    ) -> IdentityMergeResult | None:
        source = _parse_identity_id(source_identity)
        target = _parse_identity_id(target_identity)
        if source is None or target is None or source == target:
            return None
        source_kind, source_id = source
        target_kind, target_id = target
        if source_kind == target_kind:
            return None

        repository = self.repository()
        paths = self.paths()
        if repository is None or paths is None:
            return None
        state_repository = FaceStateRepository(paths.state_db_path)
        redirects = {
            (redirect.source_kind, redirect.source_id): (
                redirect.target_kind,
                redirect.target_id,
            )
            for redirect in state_repository.get_identity_redirects()
        }
        existing_target = redirects.get(source)
        if existing_target == target:
            repository.refresh_all_group_assets()
            return IdentityMergeResult(
                merged=True,
                source_kind=source_kind,
                source_id=source_id,
                target_kind=target_kind,
                target_id=target_id,
                group_redirects={},
            )
        if existing_target is not None or target in redirects:
            return None

        person_summaries = {
            summary.person_id: summary
            for summary in repository.get_person_summaries(include_hidden=True)
        }
        pet_root = ensure_work_dir(self._library_root) / "pets"
        pet_repository = PetRepository(
            pet_root / "pet_index.db",
            pet_root / "pet_state.db",
        )
        pet_summaries = {
            summary.pet_id: summary
            for summary in pet_repository.get_pet_summaries(include_hidden=True)
        }

        source_hidden = self._identity_hidden(
            source_kind, source_id, person_summaries, pet_summaries
        )
        target_hidden = self._identity_hidden(
            target_kind, target_id, person_summaries, pet_summaries
        )
        if source_hidden is None or target_hidden is None or source_hidden != target_hidden:
            return None

        ensured = state_repository.merge_identity_redirect_and_groups(
            source_kind=source_kind,
            source_id=source_id,
            target_kind=target_kind,
            target_id=target_id,
        )
        if not ensured.succeeded:
            return None
        repository.refresh_all_group_assets()
        return IdentityMergeResult(
            merged=True,
            source_kind=source_kind,
            source_id=source_id,
            target_kind=target_kind,
            target_id=target_id,
            group_redirects=ensured.group_redirects,
        )

    def reassign_detection_identity(
        self,
        *,
        source_kind: str,
        source_annotation_id: str,
        target_identity: str,
    ) -> bool:
        """Assign one detection to a cross-kind identity without converting it."""

        if self._library_root is None or source_kind not in {"person", "pet"}:
            return False
        if not self._ensure_mutation_coordinator().projections_ready():
            return False
        target = _parse_identity_id(target_identity)
        if target is None or target[0] == source_kind or not source_annotation_id:
            return False
        target_kind, target_id = target
        repository = self.repository()
        paths = self.paths()
        if repository is None or paths is None:
            return False
        target_exists = (
            self.has_cluster(target_id) if target_kind == "person" else self.has_pet(target_id)
        )
        if not target_exists:
            return False
        if source_kind == "person":
            source_exists = repository.has_face(source_annotation_id)
        else:
            pet_root = ensure_work_dir(self._library_root) / "pets"
            source_exists = (
                PetRepository(
                    pet_root / "pet_index.db",
                    pet_root / "pet_state.db",
                ).get_detection(source_annotation_id)
                is not None
            )
        if not source_exists:
            return False

        payload = {
            "source_kind": source_kind,
            "source_annotation_id": source_annotation_id,
            "target_kind": target_kind,
            "target_id": target_id,
        }
        journal = self._ensure_mutation_coordinator()
        journal.register_recovery_handler(
            {"recognition_detection_assignment"},
            self._recover_assignment_operation,
        )
        with journal.try_mutation_scope() as acquired:
            if not acquired or not journal.recover_pending():
                return False
            payload["source_annotation_key"] = FaceStateRepository(
                paths.state_db_path
            ).annotation_identity_key(source_kind, source_annotation_id)
            operation_id = journal.try_prepare("recognition_detection_assignment", payload)
            if operation_id is None:
                return False
            changed = apply_detection_assignment_with_group_refresh(
                self._library_root,
                payload,
            )
            if not changed:
                journal.transition(operation_id, "finalized", error="assignment_rejected")
                return False
            journal.commit_and_dispatch(
                operation_id,
                {"kind": "recognition_detection_assignment", **payload},
                lambda: None,
            )
            return True

    def delete_face(self, annotation_face_id: str) -> bool:
        if self._library_root is None or not annotation_face_id:
            return False
        coordinator = self.coordinator
        if coordinator is None:
            return False
        event = coordinator.delete_face(annotation_face_id)
        return event is not None

    def move_face_to_person(self, annotation_face_id: str, target_person_id: str) -> bool:
        if self._library_root is None or not annotation_face_id or not target_person_id:
            return False
        coordinator = self.coordinator
        if coordinator is None:
            return False
        event = coordinator.move_face_to_person(
            annotation_face_id,
            target_person_id,
        )
        return event is not None

    def move_face_to_new_person(self, annotation_face_id: str, new_name: str) -> str | None:
        normalized_name = str(new_name or "").strip()
        if self._library_root is None or not annotation_face_id or not normalized_name:
            return None
        new_person_id = uuid.uuid4().hex
        coordinator = self.coordinator
        if coordinator is None:
            return None
        event = coordinator.move_face_to_new_person(
            annotation_face_id,
            new_person_id,
            normalized_name,
        )
        return new_person_id if event is not None else None

    def cluster_asset_ids(self, person_id: str, *, include_unavailable: bool = False) -> list[str]:
        repository = self.repository()
        if repository is None or self._library_root is None:
            return []
        if person_id in self._redirected_source_ids("person"):
            return []
        asset_ids = repository.get_asset_ids_by_person(person_id)
        return asset_ids if include_unavailable else self._valid_asset_ids(asset_ids)

    def build_cluster_query(self, person_id: str) -> AssetQuery:
        return AssetQuery(asset_ids=self.cluster_asset_ids(person_id))

    def has_cluster(self, person_id: str) -> bool:
        repository = self.repository()
        if repository is None or not person_id:
            return False
        if person_id in self._redirected_source_ids("person"):
            return False
        return any(
            summary.person_id == person_id
            for summary in repository.get_person_summaries(include_hidden=True)
        )

    def group_asset_ids(
        self, group_id: str, *, include_unavailable: bool = False, use_cache: bool = True,
    ) -> list[str]:
        repository = self.repository()
        if repository is None or self._library_root is None:
            return []
        asset_ids = repository.get_common_asset_ids_for_group(group_id, use_cache=use_cache)
        return asset_ids if include_unavailable else self._valid_asset_ids(asset_ids)

    def build_group_query(self, group_id: str) -> AssetQuery:
        return AssetQuery(asset_ids=self.group_asset_ids(group_id))

    def has_group(self, group_id: str) -> bool:
        return self.get_group_summary(group_id) is not None

    def has_pet(self, pet_id: str) -> bool:
        if pet_id in self._redirected_source_ids("pet"):
            return False
        return any(
            summary.pet_id == pet_id
            for summary in self._list_pet_summaries(include_candidates=True)
        )

    def list_asset_face_annotations(self, asset_id: str) -> list[AssetFaceAnnotation]:
        repository = self.repository()
        if repository is None or not asset_id:
            return []
        asset_repository = self.asset_repository
        if asset_repository is not None:
            rows_by_id = asset_repository.get_rows_by_ids([asset_id])
            if asset_id not in rows_by_id:
                return []
        return repository.list_asset_face_annotations(asset_id)

    def list_person_name_suggestions(self) -> list[PersonSummary]:
        return [
            summary
            for summary in self.list_clusters()
            if isinstance(summary.name, str) and summary.name.strip()
        ]

    def add_manual_face(
        self,
        *,
        asset_id: str,
        requested_box: tuple[int, int, int, int],
        name_or_none: str | None,
        person_id: str | None = None,
    ) -> ManualFaceAddResult:
        repository = self.repository()
        paths = self.paths()
        library_root = self._library_root
        asset_repository = self.asset_repository
        if (
            repository is None
            or asset_repository is None
            or paths is None
            or library_root is None
            or not asset_id
        ):
            raise ManualFaceValidationError("Manual face tagging is unavailable right now.")

        row = asset_repository.get_rows_by_ids([asset_id]).get(asset_id)
        if row is None:
            raise ManualFaceValidationError("The selected photo is no longer available.")
        asset_rel = str(row.get("rel") or row.get("path") or "").strip()
        if not asset_rel:
            raise ManualFaceValidationError("The selected photo path could not be resolved.")
        try:
            image_path = resolve_library_asset_path(library_root, asset_rel)
        except LibraryAssetPathError as exc:
            raise ManualFaceValidationError("The selected photo path is invalid.") from exc
        if not image_path.is_file():
            raise ManualFaceValidationError("The selected photo file could not be found.")

        resolved_person_id, preferred_name, created_new_person = self._resolve_manual_face_person(
            repository,
            person_id=person_id,
            name_or_none=name_or_none,
        )
        face = build_manual_face_record(
            asset_id=asset_id,
            asset_rel=asset_rel,
            image_path=image_path,
            requested_box=requested_box,
            thumbnail_dir=paths.thumbnail_dir,
            target_person_id=resolved_person_id,
        )
        coordinator = self.coordinator
        if coordinator is None:
            raise ManualFaceValidationError("Manual face tagging is unavailable right now.")
        add_result = coordinator.add_manual_face(
            face,
            person_name=preferred_name,
        )
        if add_result is None:
            raise ManualFaceValidationError("Manual face tagging is unavailable right now.")
        return ManualFaceAddResult(
            asset_id=asset_id,
            face_id=face.face_id,
            person_id=resolved_person_id,
            created_new_person=created_new_person,
        )

    def face_status_counts(self) -> dict[str, int]:
        if self._library_root is None or self.asset_repository is None:
            return {}
        return self.asset_repository.count_by_face_status()

    def mark_asset_retry(self, asset_id: str) -> bool:
        return self._mark_asset_status(asset_id, FACE_STATUS_RETRY)

    def mark_asset_skipped(self, asset_id: str) -> bool:
        return self._mark_asset_status(asset_id, FACE_STATUS_SKIPPED)

    def _mark_asset_status(self, asset_id: str, status: str) -> bool:
        asset_repository = self.asset_repository
        if self._library_root is None or asset_repository is None or not asset_id:
            return False
        normalized = normalize_face_status(status)
        if normalized is None:
            return False
        coordinator = self.coordinator
        return bool(coordinator and coordinator.mark_asset_status(asset_id, normalized))

    def _build_group_summary(
        self,
        repository: FaceRepository,
        group: PeopleGroupRecord,
        summaries_by_id: dict[str, PersonSummary],
        pet_summaries_by_id: dict[str, PetSummary],
        cover_paths_by_asset_id: dict[str, Path] | None = None,
    ) -> PeopleGroupSummary | None:
        if self._library_root is None:
            return None
        members = tuple(
            summaries_by_id[person_id]
            for person_id in group.member_person_ids
            if person_id in summaries_by_id
        )
        pet_members = tuple(
            pet_summaries_by_id[member.entity_id]
            for member in group.member_entities
            if member.kind == "pet" and member.entity_id in pet_summaries_by_id
        )
        if len(members) + len(pet_members) < 2:
            return None

        asset_ids = self._valid_asset_ids(repository.get_common_asset_ids_for_group(group.group_id), include_unknown=True)
        cover_asset_id = repository.get_group_cover_asset_id(group.group_id)
        cover_candidates = []
        if cover_asset_id is not None:
            cover_candidates.append(cover_asset_id)
        cover_candidates.extend(asset_id for asset_id in asset_ids if asset_id != cover_asset_id)

        return PeopleGroupSummary(
            group_id=group.group_id,
            name=_format_group_name(_identity_display_names(members, pet_members)),
            member_person_ids=tuple(member.person_id for member in members),
            members=members,
            asset_count=len(asset_ids),
            cover_asset_path=self._cover_asset_path(
                cover_candidates,
                rows_by_id=cover_paths_by_asset_id,
            ),
            created_at=group.created_at,
            member_entities=group.member_entities,
            pet_members=pet_members,
        )

    def _build_group_summaries(
        self,
        repository: FaceRepository,
        groups: list[PeopleGroupRecord],
        summaries_by_id: dict[str, PersonSummary],
        pet_summaries_by_id: dict[str, PetSummary],
    ) -> list[PeopleGroupSummary]:
        prepared: list[
            tuple[
                PeopleGroupRecord,
                tuple[PersonSummary, ...],
                tuple[PetSummary, ...],
                list[str],
                list[str],
            ]
        ] = []
        all_cover_candidate_ids: list[str] = []
        for group in groups:
            members = tuple(
                summaries_by_id[person_id]
                for person_id in group.member_person_ids
                if person_id in summaries_by_id
            )
            pet_members = tuple(
                pet_summaries_by_id[member.entity_id]
                for member in group.member_entities
                if member.kind == "pet" and member.entity_id in pet_summaries_by_id
            )
            if len(members) + len(pet_members) < 2:
                continue
            asset_ids = self._valid_asset_ids(
                repository.get_common_asset_ids_for_group(group.group_id), include_unknown=True
            )
            cover_asset_id = repository.get_group_cover_asset_id(group.group_id)
            cover_candidates = []
            if cover_asset_id is not None:
                cover_candidates.append(cover_asset_id)
            cover_candidates.extend(
                asset_id for asset_id in asset_ids if asset_id != cover_asset_id
            )
            all_cover_candidate_ids.extend(cover_candidates)
            prepared.append((group, members, pet_members, asset_ids, cover_candidates))

        cover_paths_by_asset_id = self._cover_asset_paths(all_cover_candidate_ids)
        summaries: list[PeopleGroupSummary] = []
        for group, members, pet_members, asset_ids, cover_candidates in prepared:
            summary = PeopleGroupSummary(
                group_id=group.group_id,
                name=_format_group_name(_identity_display_names(members, pet_members)),
                member_person_ids=tuple(member.person_id for member in members),
                members=members,
                asset_count=len(asset_ids),
                cover_asset_path=self._cover_asset_path(
                    cover_candidates,
                    rows_by_id=cover_paths_by_asset_id,
                ),
                created_at=group.created_at,
                member_entities=group.member_entities,
                pet_members=pet_members,
            )
            summaries.append(summary)
        return summaries

    def _list_pet_summaries(
        self,
        *,
        include_candidates: bool = False,
    ) -> list[PetSummary]:
        if self._library_root is None:
            return []
        pet_root = ensure_work_dir(self._library_root) / "pets"
        repository = PetRepository(
            pet_root / "pet_index.db",
            pet_root / "pet_state.db",
        )
        face_paths = self.paths()
        redirects = (
            FaceStateRepository(face_paths.state_db_path).get_identity_redirects()
            if face_paths is not None
            else []
        )
        redirected_pets = {
            redirect.source_id for redirect in redirects if redirect.source_kind == "pet"
        }
        summaries = [
            summary
            for summary in repository.get_pet_summaries(include_hidden=True, include_empty_profiles=True)
            if summary.pet_id not in redirected_pets
            and (
                include_candidates
                or summary.promotion_state in VISIBLE_PROMOTION_STATES
            )
        ]
        assets_by_pet = repository.get_asset_ids_by_pets(summary.pet_id for summary in summaries)
        source_pet_ids = tuple(
            dict.fromkeys(
                redirect.source_id
                for redirect in redirects
                if redirect.source_kind == "pet"
                and redirect.target_kind == "pet"
                and redirect.target_id in assets_by_pet
            )
        )
        source_pet_assets = (
            repository.get_asset_ids_by_pets(source_pet_ids) if source_pet_ids else {}
        )
        source_person_ids = tuple(
            dict.fromkeys(
                redirect.source_id
                for redirect in redirects
                if redirect.source_kind == "person"
                and redirect.target_kind == "pet"
                and redirect.target_id in assets_by_pet
            )
        )
        face_repository = self.repository()
        source_person_assets = (
            face_repository.get_asset_ids_by_people(source_person_ids)
            if face_repository is not None and source_person_ids
            else {}
        )
        for redirect in redirects:
            if redirect.target_kind != "pet" or redirect.target_id not in assets_by_pet:
                continue
            source_assets = (
                source_person_assets.get(redirect.source_id, ())
                if redirect.source_kind == "person"
                else source_pet_assets.get(redirect.source_id, ())
            )
            assets_by_pet[redirect.target_id] = list(
                dict.fromkeys((*assets_by_pet[redirect.target_id], *source_assets))
            )
        all_asset_ids = list(
            dict.fromkeys(
                asset_id for asset_ids in assets_by_pet.values() for asset_id in asset_ids
            )
        )
        valid_ids = set(self._valid_asset_ids(all_asset_ids, include_unknown=True))
        return [
            replace(
                summary,
                asset_count=sum(
                    asset_id in valid_ids for asset_id in assets_by_pet.get(summary.pet_id, ())
                ),
            )
            for summary in summaries
        ]

    def _valid_asset_ids(self, asset_ids: list[str], *, include_unknown: bool = False) -> list[str]:
        if self._library_root is None or not asset_ids:
            return []
        asset_repository = self.asset_repository
        if asset_repository is None:
            return list(asset_ids)
        from iPhoto.application.ports.recognition_queries import ActiveAssetQueryPort

        if isinstance(asset_repository, ActiveAssetQueryPort):
            active = asset_repository.get_active_asset_ids(asset_ids)
            if include_unknown:
                active.update(asset_repository.get_uncertain_asset_ids(asset_ids))
            return [asset_id for asset_id in asset_ids if asset_id in active]
        rows_by_id = asset_repository.get_rows_by_ids(asset_ids)
        return [
            asset_id
            for asset_id in asset_ids
            if asset_id in rows_by_id and not rows_by_id[asset_id].get("is_deleted")
        ]

    def _with_valid_person_asset_counts(
        self,
        summaries: list[PersonSummary],
        repository: FaceRepository,
    ) -> list[PersonSummary]:
        if self._library_root is None or not summaries:
            return summaries
        assets_by_person = repository.get_asset_ids_by_people(
            summary.person_id for summary in summaries
        )
        all_asset_ids = list(
            dict.fromkeys(
                [asset_id for asset_ids in assets_by_person.values() for asset_id in asset_ids]
                + [summary.cover_asset_id for summary in summaries if summary.cover_asset_id]
            )
        )
        valid_ids = set(self._valid_asset_ids(all_asset_ids, include_unknown=True))
        invalid_cover_people = {
            summary.person_id
            for summary in summaries
            if summary.cover_asset_id and summary.cover_asset_id not in valid_ids
        }
        invalid_cover_people.update(
            row.person_id
            for row in summaries
            if not row.thumbnail_path
            and not row.key_face_id
            and valid_ids.intersection(assets_by_person.get(row.person_id, ()))
        )
        # A retained crop does not make a trashed source eligible as a cover.
        # Resolve a presentation fallback without rewriting the durable choice.
        candidates = (
            repository.get_person_cover_candidates(invalid_cover_people)
            if invalid_cover_people
            else {}
        )
        result = []
        for summary in summaries:
            cover_asset_id, thumbnail_path = summary.cover_asset_id, summary.thumbnail_path
            if summary.person_id in invalid_cover_people:
                eligible_ids = valid_ids.intersection(assets_by_person.get(summary.person_id, ()))
                cover_asset_id, thumbnail_path = next(
                    (
                        (candidate.asset_id, candidate.thumbnail_path)
                        for candidate in candidates.get(summary.person_id, ())
                        if candidate.asset_id in eligible_ids
                    ),
                    (None, None),
                )
            result.append(
                replace(
                    summary,
                    asset_count=sum(
                        asset_id in valid_ids
                        for asset_id in assets_by_person.get(summary.person_id, ())
                    ),
                    cover_asset_id=cover_asset_id,
                    thumbnail_path=thumbnail_path,
                )
            )
        return result

    def _redirected_source_ids(self, kind: str) -> set[str]:
        paths = self.paths()
        if paths is None:
            return set()
        return {
            redirect.source_id
            for redirect in FaceStateRepository(paths.state_db_path).get_identity_redirects()
            if redirect.source_kind == kind
        }

    def _identity_hidden(
        self,
        kind: str,
        entity_id: str,
        people: dict[str, PersonSummary],
        pets: dict[str, PetSummary],
    ) -> bool | None:
        if kind == "person":
            summary = people.get(entity_id)
        else:
            summary = pets.get(entity_id)
        if summary is None:
            return None
        return bool(summary.is_hidden)

    def _cover_asset_paths(self, asset_ids: list[str]) -> dict[str, Path]:
        if self._library_root is None or not asset_ids:
            return {}
        asset_repository = self.asset_repository
        if asset_repository is None:
            return {}
        rows_by_id = asset_repository.get_rows_by_ids(asset_ids)
        resolved: dict[str, Path] = {}
        for asset_id, row in rows_by_id.items():
            if row.get("is_deleted"):
                continue
            rel_value = row.get("rel") or row.get("path")
            if not rel_value:
                continue
            path = Path(str(rel_value))
            resolved[str(asset_id)] = path if path.is_absolute() else self._library_root / path
        return resolved

    def _cover_asset_path(
        self,
        asset_ids: list[str],
        *,
        rows_by_id: dict[str, Path] | None = None,
    ) -> Path | None:
        if self._library_root is None or not asset_ids:
            return None
        resolved_rows = rows_by_id if rows_by_id is not None else self._cover_asset_paths(asset_ids)
        for asset_id in asset_ids:
            path = resolved_rows.get(asset_id)
            if path is not None:
                return path
        return None

    def _resolve_manual_face_person(
        self,
        repository: FaceRepository,
        *,
        person_id: str | None,
        name_or_none: str | None,
    ) -> tuple[str, str | None, bool]:
        summaries = repository.get_person_summaries()
        summaries_by_id = {summary.person_id: summary for summary in summaries}
        if person_id and person_id in summaries_by_id:
            return str(person_id), None, False

        normalized_name = str(name_or_none or "").strip()
        if not normalized_name:
            raise ManualFaceValidationError("Please enter a name before saving the face.")

        matching = [
            summary
            for summary in summaries
            if isinstance(summary.name, str)
            and summary.name.strip().casefold() == normalized_name.casefold()
        ]
        if len(matching) == 1:
            return matching[0].person_id, None, False
        return uuid.uuid4().hex, normalized_name, True


def _format_group_name(names: object) -> str:
    cleaned = [str(name).strip() for name in names if name and str(name).strip()]
    if not cleaned:
        return ""
    if len(cleaned) == 1:
        return cleaned[0]
    if len(cleaned) == 2:
        return f"{cleaned[0]} and {cleaned[1]}"
    return f"{', '.join(cleaned[:-1])}, and {cleaned[-1]}"


def _identity_display_names(
    people: tuple[PersonSummary, ...],
    pets: tuple[PetSummary, ...],
) -> list[str]:
    names: list[str] = []
    for person in people:
        label = str(person.name or "").strip()
        if label:
            names.append(label)
    for pet in pets:
        label = str(pet.name or "").strip()
        if not label:
            label = "Unnamed"
        names.append(label)
    return names


def _parse_identity_id(identity_id: str) -> tuple[str, str] | None:
    text = str(identity_id or "").strip()
    if not text:
        return None
    if ":" not in text:
        return "person", text
    kind, entity_id = (part.strip() for part in text.split(":", 1))
    if kind not in {"person", "pet"} or not entity_id:
        return None
    return kind, entity_id


def _ordered_valid_person_ids(
    person_ids: list[str] | tuple[str, ...],
    summaries_by_id: dict[str, PersonSummary],
) -> list[str]:
    valid: list[str] = []
    seen: set[str] = set()
    for person_id in person_ids:
        if person_id in seen or person_id not in summaries_by_id:
            continue
        seen.add(person_id)
        valid.append(person_id)
    return valid


def _ordered_valid_identity_members(
    member_ids: list[str] | tuple[str, ...],
    summaries_by_id: dict[str, PersonSummary],
    pet_summaries_by_id: dict[str, PetSummary],
) -> list[IdentityGroupMember]:
    valid: list[IdentityGroupMember] = []
    seen: set[tuple[str, str]] = set()
    for raw_id in member_ids:
        text = str(raw_id or "").strip()
        if not text:
            continue
        if ":" in text:
            kind, entity_id = (part.strip() for part in text.split(":", 1))
        else:
            kind, entity_id = "person", text
        if kind == "person" and entity_id not in summaries_by_id:
            continue
        if kind == "pet" and entity_id not in pet_summaries_by_id:
            continue
        key = (kind, entity_id)
        if key in seen:
            continue
        seen.add(key)
        valid.append(IdentityGroupMember(kind=kind, entity_id=entity_id))
    return valid
