"""Library-scoped People service composition."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..application.ports import PeopleAssetRepositoryPort
from ..cache.index_store import get_global_repository
from ..people.service import PeopleService
from ..application.ports.recognition_queries import ActiveAssetQueryPort

if TYPE_CHECKING:
    from ..people.index_coordinator import PeopleIndexCoordinator
    from ..recognition.mutation_coordinator import RecognitionMutationCoordinator


class IndexStorePeopleAssetRepository:
    """Adapt the current global index store for People status bookkeeping."""

    def __init__(
        self,
        library_root: Path,
        *,
        repository_factory: Callable[[Path], Any] | None = None,
    ) -> None:
        self.library_root = Path(library_root)
        self._repository_factory = repository_factory or get_global_repository

    def get_rows_by_ids(self, asset_ids: Iterable[str]) -> dict[str, dict[str, Any]]:
        return {
            str(asset_id): dict(row)
            for asset_id, row in self._repository().get_rows_by_ids(asset_ids).items()
        }

    def get_rows_by_rels(self, rels: Iterable[str]) -> dict[str, dict[str, Any]]:
        return self._repository().get_rows_by_rels(rels)

    def get_uncertain_asset_ids(self, asset_ids: Iterable[str]) -> set[str]:
        repository = self._repository()
        return (
            repository.get_uncertain_asset_ids(asset_ids)
            if isinstance(repository, ActiveAssetQueryPort)
            else set()
        )

    def get_active_asset_ids(self, asset_ids: Iterable[str]) -> set[str]:
        repository = self._repository()
        if isinstance(repository, ActiveAssetQueryPort):
            return repository.get_active_asset_ids(asset_ids)
        return {
            key
            for key, row in repository.get_rows_by_ids(asset_ids).items()
            if not row.get("is_deleted")
        }

    def read_rows_by_face_status(
        self,
        statuses: Iterable[str],
        *,
        limit: int | None = None,
    ) -> Iterator[dict[str, Any]]:
        for row in self._repository().read_rows_by_face_status(statuses, limit=limit):
            if isinstance(row, dict):
                yield dict(row)

    def update_face_status(self, asset_id: str, status: str) -> None:
        self._repository().update_face_status(asset_id, status)

    def update_face_statuses(
        self,
        asset_ids: Iterable[str],
        status: str,
        *,
        expected_statuses: tuple[str | None, ...] | None = None,
    ) -> None:
        repository = self._repository()
        if expected_statuses is None:
            repository.update_face_statuses(asset_ids, status)
        else:
            repository.update_face_statuses(asset_ids, status, expected_statuses=expected_statuses)

    def reset_face_statuses_for_pipeline_upgrade(self) -> int:
        return int(self._repository().reset_face_statuses_for_pipeline_upgrade())

    def count_by_face_status(self) -> dict[str, int]:
        return dict(self._repository().count_by_face_status())

    def _repository(self) -> Any:
        return self._repository_factory(self.library_root)


def create_people_asset_repository(
    library_root: Path,
    *,
    repository_factory: Callable[[Path], Any] | None = None,
) -> PeopleAssetRepositoryPort:
    """Create the current People asset-index adapter."""

    return IndexStorePeopleAssetRepository(
        Path(library_root),
        repository_factory=repository_factory,
    )


def create_people_service(
    library_root: Path,
    *,
    asset_repository: PeopleAssetRepositoryPort | None = None,
    coordinator: PeopleIndexCoordinator | None = None,
    mutation_coordinator: RecognitionMutationCoordinator | None = None,
    repository_factory: Callable[[Path], Any] | None = None,
) -> PeopleService:
    """Create a session-bound People service for one library."""

    root = Path(library_root)
    repository = asset_repository or create_people_asset_repository(
        root,
        repository_factory=repository_factory,
    )
    if coordinator is not None:
        coordinator.set_asset_repository(repository)
    return PeopleService(
        root,
        asset_repository=repository,
        coordinator=coordinator,
        mutation_coordinator=mutation_coordinator,
    )


__all__ = [
    "IndexStorePeopleAssetRepository",
    "create_people_asset_repository",
    "create_people_service",
]
