"""Runtime-owned asset repository and thumbnail service rebinding."""

from __future__ import annotations

from pathlib import Path

from ...application.ports import AssetRepositoryPort, EditServicePort
from ...cache.index_store import get_global_repository
from ...utils.pathutils import ensure_work_dir
from .thumbnail_cache_service import ThumbnailCacheService


class UnboundAssetRepository:
    """Sentinel used before a real library session is available.

    It intentionally performs no filesystem work.  GUI startup may hold this
    object briefly, but collection services are rebound before issuing queries.
    """

    library_root: Path | None = None
    path: Path | None = None

    def close(self) -> None:
        return None

    def __getattr__(self, name: str):
        raise RuntimeError(f"Asset repository is unbound; cannot use {name}")


class LibraryAssetRuntime:
    """Own library-bound asset services so GUI code only rebinds roots."""

    def __init__(self, library_root: Path | None = None) -> None:
        self._assets: AssetRepositoryPort
        self._thumbnail_service = ThumbnailCacheService(self._cache_root(library_root))
        self.bind_library_root(library_root)

    @property
    def assets(self) -> AssetRepositoryPort:
        return self._assets

    @property
    def repository(self) -> AssetRepositoryPort:
        return self._assets

    @property
    def thumbnail_service(self) -> ThumbnailCacheService:
        return self._thumbnail_service

    def bind_edit_service(self, edit_service: EditServicePort | None) -> None:
        """Bind the current library session edit surface into thumbnail rendering."""

        setter = getattr(self._thumbnail_service, "set_edit_service", None)
        if callable(setter):
            setter(edit_service)

    def bind_foreground_activity(self, activity) -> None:
        """Keep admission binding behind the same runtime-owned cache boundary."""
        self._thumbnail_service.bind_foreground_activity(activity)

    def bind_thumbnail_state_service(self, service) -> None:
        """Bind conditional artifact publication to the active library index."""

        setter = getattr(self._thumbnail_service, "set_thumbnail_state_service", None)
        if callable(setter):
            setter(service)

    def bind_library_root(self, library_root: Path | None) -> None:
        """Rebuild the asset repository and cache path for *library_root*."""

        if library_root is None:
            self._assets = UnboundAssetRepository()  # type: ignore[assignment]
            self._thumbnail_service.set_disk_cache_path(self._cache_root(None))
            return
        next_assets = get_global_repository(self._repository_root(library_root))
        self._assets = next_assets
        self._thumbnail_service.set_disk_cache_path(self._cache_root(library_root))

    def shutdown(self) -> None:
        self._thumbnail_service.shutdown()
        close = getattr(self._assets, "close", None)
        if callable(close):
            close()

    def _repository_root(self, library_root: Path | None) -> Path:
        if library_root is None:
            raise RuntimeError("Cannot resolve a repository root without a library")
        return Path(library_root)

    def _cache_root(self, library_root: Path | None) -> Path | None:
        if library_root is None:
            return None
        return ensure_work_dir(library_root) / "cache" / "thumbs"


__all__ = ["LibraryAssetRuntime", "UnboundAssetRepository"]
