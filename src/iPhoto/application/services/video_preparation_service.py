"""Library-scoped, worker-only preparation of video presentation data."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from threading import Event
from types import MappingProxyType
from typing import Any

from ..ports.media import EditServicePort, VideoMetadataPort
from ...domain.video_metadata import FileRevision, SDR_VIDEO_TRANSFERS, VideoMetadata, VideoOpenPolicy
from ...errors import AssetNotFoundError


class VideoPreparationDeferred(Exception):
    """Opening this source requires a confirmed gesture."""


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
    try_limited_preview_probe: bool = False
    try_fast_open: bool = False
    fast_open_exclusions: frozenset[tuple[Path, FileRevision]] = frozenset()
    speculative: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "info", _frozen(self.info))
        object.__setattr__(self, "adjustments", _frozen(self.adjustments))


@dataclass(frozen=True, slots=True)
class ResolvedVideoSource:
    asset_id: str
    media_path: Path
    adjustment_path: Path
    revision: FileRevision
    limited_probe: bool = False
    open_policy: VideoOpenPolicy | None = None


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
    sidecar_revision: FileRevision | None = None
    preview_header_verified: bool = False
    source_revision: FileRevision | None = None
    open_policy: VideoOpenPolicy | None = None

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
        live_partner: Callable[[str, Path], dict | None] | None = None,
        library_root: Path | None = None,
    ) -> None:
        self._edit = edit
        self._metadata = metadata
        self._live_partner = live_partner
        self._library_root = library_root
        self._closed = Event()

    def close(self) -> None:
        self._closed.set()

    def _media_path(self, request: VideoPreparationRequest, *, verify_pair: bool) -> Path:
        path = request.media_path
        if request.is_live and (path is None or verify_pair) and self._live_partner is not None:
            row = self._live_partner(request.asset_id, request.adjustment_path)
            path = None
            if row and row.get("rel") and self._library_root is not None:
                path = self._library_root / str(row["rel"])
        if path is None:
            raise FileNotFoundError("Live Photo motion is unavailable")
        return path

    def _identify_media(self, path: Path) -> tuple[Path, FileRevision, bool]:
        # Only a missing original can request index repair. Missing sidecars
        # and probe executables have independent recovery paths.
        try:
            return self._metadata.identify_source(path)
        except FileNotFoundError as exc:
            raise AssetNotFoundError(exc.strerror or str(exc)) from exc

    def verify_source(
        self, request: VideoPreparationRequest, prepared: PreparedVideo, *, cancelled: Callable[[], bool],
    ) -> None:
        """Revalidate the file and sidecar after Qt has opened the speculative source."""
        if self._closed.is_set() or cancelled():
            raise InterruptedError("Video preparation cancelled")
        path = self._media_path(request, verify_pair=True)
        resolved, revision, _ = self._identify_media(path)
        if resolved != prepared.media_path or revision != prepared.source_revision:
            raise OSError("Video source changed during preview preparation")
        if prepared.sidecar_path is not None:
            try:
                _, sidecar_revision, _ = self._metadata.identify_source(prepared.sidecar_path)
            except FileNotFoundError:
                sidecar_revision = None
            if sidecar_revision != prepared.sidecar_revision:
                raise OSError("Edit sidecar changed during preview preparation")
        if self._closed.is_set() or cancelled():
            raise InterruptedError("Video preparation cancelled")

    def _fast_facts(self, request, path, revision, cancelled):
        if (path, revision) in request.fast_open_exclusions:
            return None, None
        facts = self._metadata.fast_open_metadata(path, revision, cancelled=cancelled)
        if facts is None or not facts.duration_sec:
            return None, None
        return facts, VideoOpenPolicy(round(facts.duration_sec * 1000), facts.natural_zero_start)

    def resolve_fast_source(
        self, request: VideoPreparationRequest, *, cancelled: Callable[[], bool],
    ) -> ResolvedVideoSource | None:
        """Worker-only hover check. Never look up Live partners, edits or full metadata."""
        def stopped() -> bool:
            return self._closed.is_set() or cancelled()

        path = request.media_path
        if (stopped() or request.is_live or not request.try_fast_open or path is None
                or path.suffix.lower() not in {".mov", ".mp4"} or not self._metadata.can_preload(path)):
            return None
        resolved, revision, local = self._metadata.identify_source(path)
        if not local or stopped() or (resolved != path and not self._metadata.can_preload(resolved)):
            return None
        _, policy = self._fast_facts(request, resolved, revision, stopped)
        if not policy or stopped() or self._metadata.identify_source(path) != (resolved, revision, True):
            return None
        return ResolvedVideoSource(request.asset_id, resolved, request.adjustment_path, revision, open_policy=policy)

    def prepare(
        self,
        request: VideoPreparationRequest,
        *,
        cancelled: Callable[[], bool] = lambda: False,
        on_source_resolved: Callable[[ResolvedVideoSource], None] | None = None,
    ) -> PreparedVideo:
        def check() -> None:
            if self._closed.is_set() or cancelled():
                raise InterruptedError("Video preparation cancelled")

        check()
        # Detail may already have handed its motion URL to Qt. Keep that URL
        # fixed and reject a changed pairing at delivery. Preview can resolve
        # the current partner before opening a player on every platform.
        path = self._media_path(request, verify_pair=not request.allow_qt_metadata_fallback)
        # Confirmation allows ordinary probing on remote volumes. It does not
        # establish locality for random-access header reads or early Qt loading.
        check_locality = (
            request.speculative or request.try_fast_open or request.try_limited_preview_probe
            or request.prefer_preview_header or on_source_resolved is not None
        )
        # Windows recall-on-open can be detected only before resolving the file.
        local_entry = check_locality and self._metadata.can_preload(path)
        if request.speculative and not local_entry:
            raise VideoPreparationDeferred
        resolved_path, source_revision, resident = self._identify_media(path)
        check()
        local_source = local_entry and resident and (
            resolved_path == path or self._metadata.can_preload(resolved_path)
        )
        if request.speculative and not local_source:
            raise VideoPreparationDeferred
        # A Live Photo's Gallery row describes HEIC/JPEG geometry, not its MOV.
        hints = {} if request.is_live else request.info

        def is_cancelled() -> bool:
            return self._closed.is_set() or cancelled()

        def full_metadata() -> VideoMetadata:
            return self._metadata.prepare_resolved(
                resolved_path, source_revision, hints,
                allow_qt_fallback=request.allow_qt_metadata_fallback, cancelled=is_cancelled,
            )

        adjustments, trim = request.adjustments, request.trim_range_ms
        adjusted = request.adjusted_preview
        visible = bool(adjustments) or trim is not None
        persisted_edits = self._edit if request.use_persisted_edits else None
        header = None
        open_policy = None
        fast_candidate = request.try_fast_open and not request.is_live and path.suffix.lower() in {".mov", ".mp4"}
        if (
            local_source and on_source_resolved is None
            and not fast_candidate
            and request.prefer_preview_header
            and not request.is_live
            and not request.allow_qt_metadata_fallback
            and not (visible or adjusted)
            and (persisted_edits is None or not persisted_edits.sidecar_exists(request.adjustment_path))
        ):
            header = self._metadata.prepare_preview_header(resolved_path, cancelled=is_cancelled)
        fast_facts = None
        if local_source and fast_candidate:
            fast_facts, open_policy = self._fast_facts(
                request, resolved_path, source_revision, is_cancelled,
            )
        limited_verified = (
            not open_policy and local_source and request.try_limited_preview_probe and not request.is_live
            and not (visible or adjusted)
            and self._metadata.supports_limited_preview_probe(resolved_path, source_revision)
            and (persisted_edits is None or not persisted_edits.sidecar_exists(request.adjustment_path))
        )
        check()
        if local_source and on_source_resolved is not None:
            on_source_resolved(ResolvedVideoSource(
                request.asset_id, resolved_path, request.adjustment_path, source_revision, limited_verified,
                open_policy,
            ))
        metadata = header[3] if header is not None else fast_facts or full_metadata()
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
            if state.sidecar_exists:
                limited_verified = False
            if header is not None and state.sidecar_exists:
                # The sidecar appeared while the container header was being read.
                header = None
                metadata = full_metadata()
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
        result = PreparedVideo(
            request.asset_id,
            resolved_path,
            request.adjustment_path,
            source_revision.size_bytes,
            source_revision.mtime_ns,
            metadata,
            adjustments,
            trim,
            adjusted,
            visible,
            sidecar_path,
            sidecar_revision,
            preview_header_verified=header is not None or limited_verified,
            source_revision=source_revision,
            open_policy=open_policy,
        )
        self.verify_source(request, result, cancelled=is_cancelled)
        return result
