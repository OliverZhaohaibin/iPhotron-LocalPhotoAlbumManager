"""Media, metadata, thumbnail, and edit sidecar ports."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol, TYPE_CHECKING
from collections.abc import Mapping

from ...domain.video_metadata import FileRevision, VideoMetadata

if TYPE_CHECKING:
    from ..services.video_preparation_service import PreparedVideo, ResolvedVideoSource, VideoPreparationRequest


class VideoPreparationPort(Protocol):
    def resolve_fast_source(
        self, request: VideoPreparationRequest, *, cancelled: Callable[[], bool],
    ) -> ResolvedVideoSource | None:
        """Check eligibility only. Do not prepare edits or fall back to a full probe."""
        ...

    def prepare(
        self, request: VideoPreparationRequest, *, cancelled: Callable[[], bool] = lambda: False,
        on_source_resolved: Callable[[ResolvedVideoSource], None] | None = None,
    ) -> PreparedVideo:
        """Prepare immutable video state through the bound session on a worker."""

    def verify_source(
        self, request: VideoPreparationRequest, prepared: PreparedVideo, *, cancelled: Callable[[], bool],
    ) -> None:
        """Recheck an opened preview source and its edit version on a worker."""

    def close(self) -> None:
        """Reject preparation after the owning session closes."""


class VideoMetadataPort(Protocol):
    def can_preload(self, path: Path) -> bool:
        """Reject remote or non-resident files before speculative file access."""
        ...

    def fast_open_metadata(
        self, path: Path, revision: FileRevision, *, cancelled: Callable[[], bool] | None = None,
    ) -> VideoMetadata | None:
        """Check layout and self-describing tracks for a resolved local file."""

    def identify_source(self, path: Path) -> tuple[Path, FileRevision, bool]:
        """Return canonical file identity and whether it is safe to open speculatively."""

    def prepare_resolved(
        self, path: Path, revision: FileRevision, hints: Mapping[str, Any],
        *, allow_qt_fallback: bool = False, cancelled: Callable[[], bool] | None = None,
    ) -> VideoMetadata:
        """Read facts for the already resolved source version."""

    def supports_limited_preview_probe(self, path: Path, revision: FileRevision) -> bool:
        """Check known format facts and the bounded front of a local MP4/MOV."""

    def prepare(
        self, path: Path, hints: Mapping[str, Any],
        *, allow_qt_fallback: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> tuple[Path, int, int, VideoMetadata]:
        """Validate file version and return container facts on a worker."""

    def prepare_preview_header(
        self, path: Path, *, cancelled: Callable[[], bool] | None = None,
    ) -> tuple[Path, int, int, VideoMetadata] | None:
        """Return verified header facts when suitable for a raw preview."""


class MediaScannerPort(Protocol):
    """Discover media rows for a scan scope without deciding persistence policy."""

    def scan(
        self,
        root: Path,
        include: Iterable[str],
        exclude: Iterable[str],
        *,
        existing_index: dict[str, dict[str, Any]] | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
        recursive: bool = True,
    ) -> Iterator[dict[str, Any]]:
        """Yield normalized scan rows."""


class MetadataReaderPort(Protocol):
    """Read and normalize media metadata."""

    def get_metadata_batch(self, paths: list[Path]) -> list[dict[str, Any]]:
        """Return raw metadata payloads for *paths*."""

    def normalize_metadata(
        self,
        root: Path,
        file_path: Path,
        raw_metadata: dict[str, Any],
    ) -> dict[str, Any]:
        """Normalize one metadata payload into the index row shape."""


class MetadataWriterPort(Protocol):
    """Best-effort writer for explicit user metadata updates."""

    def write_gps_metadata(
        self,
        path: Path,
        *,
        latitude: float,
        longitude: float,
        is_video: bool,
    ) -> None:
        """Write GPS metadata to an original media file."""


class LocationMetadataPort(Protocol):
    """Metadata boundary for explicit user location assignment."""

    def write_gps_metadata(
        self,
        path: Path,
        *,
        latitude: float,
        longitude: float,
        is_video: bool,
    ) -> None:
        """Best-effort write GPS metadata to an original media file."""

    def read_back_metadata(
        self,
        path: Path,
        *,
        is_video: bool,
        existing_metadata: dict[str, Any] | None,
    ) -> dict[str, Any]:
        """Return refreshed metadata after a successful file write."""


class ThumbnailRendererPort(Protocol):
    """Render thumbnails without exposing GUI or worker ownership."""

    def render_thumbnail(self, path: Path, size: tuple[int, int]) -> Any:
        """Return a thumbnail payload for *path* at *size*."""


class EditSidecarPort(Protocol):
    """Read and write non-destructive edit sidecars."""

    def sidecar_exists(self, path: Path) -> bool:
        """Return ``True`` when *path* has a persisted sidecar file."""

    def read_adjustments(self, path: Path) -> dict[str, Any]:
        """Read persisted edit adjustments."""

    def write_adjustments(self, path: Path, adjustments: dict[str, Any]) -> None:
        """Persist edit adjustments atomically."""


@dataclass(frozen=True)
class EditRenderingState:
    """Resolved edit metadata for one asset."""

    sidecar_exists: bool
    raw_adjustments: dict[str, Any]
    resolved_adjustments: dict[str, Any]
    adjusted_preview: bool
    has_visible_edits: bool
    trim_range_ms: tuple[int, int] | None
    effective_duration_sec: float | None
    sidecar_path: Path | None = None
    sidecar_revision: FileRevision | None = None


@dataclass(frozen=True)
class EditCommitResult:
    """Durable sidecar commit and the thumbnail revision it selects."""

    thumbnail_revision: str
    retained_thumbnail: bool = False


class EditServicePort(Protocol):
    """Library-scoped edit sidecar and render-state surface."""

    def sidecar_exists(self, path: Path) -> bool:
        """Return ``True`` when *path* has a persisted sidecar file."""

    def read_adjustments(self, path: Path) -> dict[str, Any]:
        """Read persisted edit adjustments."""

    def write_adjustments(
        self,
        path: Path,
        adjustments: dict[str, Any],
    ) -> EditCommitResult:
        """Persist edits and return the selected thumbnail render revision."""

    def default_adjustments(self) -> dict[str, Any]:
        """Return the canonical default edit-session values."""

    def describe_adjustments(
        self,
        path: Path,
        *,
        duration_hint: float | None = None,
        color_stats: Any | None = None,
        include_source_revision: bool = False,
    ) -> EditRenderingState:
        """Return resolved edit metadata for *path*."""
