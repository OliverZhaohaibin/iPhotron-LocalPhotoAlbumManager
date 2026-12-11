"""Library-scoped, worker-only preparation of video presentation data."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from types import MappingProxyType
from typing import Any

from ..ports.media import EditServicePort, VideoMetadataPort
from ...domain.video_metadata import SDR_VIDEO_TRANSFERS, VideoMetadata


def _frozen(values: Mapping[str, Any]) -> Mapping[str, Any]:
    def freeze(value):
        if isinstance(value, Mapping):
            return _frozen(value)
        if isinstance(value, (list, tuple)):
            return tuple(freeze(item) for item in value)
        return value

    return MappingProxyType({key: freeze(value) for key, value in values.items()})


def _render_values(value):
    if isinstance(value, Mapping):
        return {key: _render_values(item) for key, item in value.items()}
    if isinstance(value, tuple):
        return [_render_values(item) for item in value]
    return value


@dataclass(frozen=True, slots=True)
class VideoPreparationRequest:
    asset_id: str
    adjustment_path: Path
    media_path: Path | None
    is_live: bool = False
    info: Mapping[str, Any] = field(default_factory=dict)
    adjustments: Mapping[str, Any] = field(default_factory=dict)
    trim_range_ms: tuple[int, int] | None = None
    adjusted_preview: bool = False
    use_persisted_edits: bool = True
    allow_qt_metadata_fallback: bool = False
    duration_hint: float | None = None
    prefer_preview_header: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "info", _frozen(self.info))
        object.__setattr__(self, "adjustments", _frozen(self.adjustments))


@dataclass(frozen=True, slots=True)
class PreparedVideo:
    asset_id: str
    media_path: Path
    adjustment_path: Path
    size_bytes: int
    mtime_ns: int
    metadata: VideoMetadata
    adjustments: Mapping[str, Any]
    trim_range_ms: tuple[int, int] | None
    adjusted_preview: bool
    has_visible_edits: bool
    sidecar_path: Path | None = None
    sidecar_revision: tuple[int, int] | None = None
    preview_header_verified: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "adjustments", _frozen(self.adjustments))

    def render_adjustments(self) -> dict[str, Any]:
        """Transfer an independent render-owned copy, including curves/points."""
        return _render_values(self.adjustments)

    @property
    def raster_safe(self) -> bool:
        # Qt's graphics item has a different HDR/geometry pipeline. Do not
        # silently replace the user's presentation with an unedited raw clip.
        return (
            not self.has_visible_edits
            and not self.adjusted_preview
            and self.trim_range_ms is None
            and self.metadata.rotation_cw == 0
            and self.metadata.transfer in SDR_VIDEO_TRANSFERS
        )


class VideoPreparationService:
    def __init__(
        self,
        *,
        edit: EditServicePort | None,
        metadata: VideoMetadataPort,
        live_partner: Callable[[str], dict | None] | None = None,
        library_root: Path | None = None,
    ) -> None:
        self._edit = edit
        self._metadata = metadata
        self._live_partner = live_partner
        self._library_root = library_root
        self._closed = Event()

    def close(self) -> None:
        self._closed.set()

    def prepare(
        self,
        request: VideoPreparationRequest,
        *,
        cancelled: Callable[[], bool] = lambda: False,
    ) -> PreparedVideo:
        def check() -> None:
            if self._closed.is_set() or cancelled():
                raise InterruptedError("Video preparation cancelled")

        check()
        path = request.media_path
        if path is None and request.is_live and self._live_partner is not None:
            row = self._live_partner(request.asset_id)
            if row and row.get("rel") and self._library_root is not None:
                path = self._library_root / str(row["rel"])
        if path is None:
            raise FileNotFoundError("Live Photo motion is unavailable")
        # A Live Photo's Gallery row describes HEIC/JPEG geometry, not its MOV.
        hints = {} if request.is_live else request.info
        options = {"allow_qt_fallback": True} if request.allow_qt_metadata_fallback else {}
        def is_cancelled() -> bool:
            return self._closed.is_set() or cancelled()

        options["cancelled"] = is_cancelled
        adjustments, trim = request.adjustments, request.trim_range_ms
        adjusted = request.adjusted_preview
        visible = bool(adjustments) or trim is not None
        persisted_edits = self._edit if request.use_persisted_edits else None
        header = None
        if (
            request.prefer_preview_header
            and not request.is_live
            and not request.allow_qt_metadata_fallback
            and not (visible or adjusted)
            and (persisted_edits is None or not persisted_edits.sidecar_exists(request.adjustment_path))
        ):
            header = self._metadata.prepare_preview_header(path, cancelled=is_cancelled)
        resolved_path, size, mtime_ns, metadata = header or self._metadata.prepare(path, hints, **options)
        check()
        sidecar_path = sidecar_revision = None
        if persisted_edits is not None:
            def describe_edits():
                return persisted_edits.describe_adjustments(
                    request.adjustment_path,
                    duration_hint=request.duration_hint
                    if request.duration_hint is not None
                    else metadata.duration_sec,
                    include_source_revision=True,
                )

            state = describe_edits()
            if header is not None and state.sidecar_exists:
                # The sidecar appeared while the container header was being read.
                header = None
                resolved_path, size, mtime_ns, metadata = self._metadata.prepare(path, hints, **options)
                check()
                state = describe_edits()
            adjusted, trim, visible = (
                state.adjusted_preview,
                state.trim_range_ms,
                state.has_visible_edits,
            )
            adjustments = state.resolved_adjustments if adjusted else state.raw_adjustments
            sidecar_path, sidecar_revision = state.sidecar_path, state.sidecar_revision
        check()
        return PreparedVideo(
            request.asset_id,
            resolved_path,
            request.adjustment_path,
            size,
            mtime_ns,
            metadata,
            adjustments,
            trim,
            adjusted,
            visible,
            sidecar_path,
            sidecar_revision,
            preview_header_verified=header is not None,
        )
