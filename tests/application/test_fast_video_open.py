"""Small synthetic sample tables, never a full video fixture."""

from dataclasses import replace
from io import BytesIO
from struct import pack
from unittest.mock import Mock

import pytest

from iPhoto.application.ports import EditRenderingState
from iPhoto.application.services.video_preparation_service import VideoPreparationRequest, VideoPreparationService
from iPhoto.domain.video_metadata import FileRevision
from iPhoto.errors import AssetNotFoundError
from iPhoto.infrastructure.services.video_metadata_service import FileVideoMetadataService
from iPhoto.utils import ffmpeg
from iPhoto.utils.mov_layout import late_audio_duration


def _box(kind, payload=b""):
    return pack(">I4s", 8 + len(payload), kind) + payload


def _movie(*, front=False, wide=False, gap=90000, first=30000, extra=b"", codec=b"avc1"):
    data = bytes(120000)
    mdat = (pack(">I4sQ", 1, b"mdat", len(data) + 16) + data) if wide else _box(b"mdat", data)

    def track(kind, tag, offset):
        description = _box(b"stsd", pack(">II", 0, 1) + _box(tag))
        sizes = _box(b"stsz", pack(">IIIII", 0, 0, 2, first, 4096))
        locations = _box(b"co64" if wide else b"stco", pack(">II", 0, 1) + pack(">Q" if wide else ">I", offset))
        handler = _box(b"hdlr", bytes(8) + kind)
        tables = _box(b"stbl", description + sizes + locations)
        return _box(b"trak", _box(b"mdia", handler + _box(b"minf", tables)))

    def movie(start):
        header = _box(b"mvhd", bytes(12) + pack(">II", 1000, 3000))
        video = track(b"vide", codec, start)
        audio = track(b"soun", b"lpcm", start + gap)
        return _box(b"moov", header + video + audio + extra)

    start = len(mdat) - len(data)
    if front:
        return movie(start + len(movie(0))) + mdat
    return mdat + movie(start)


@pytest.mark.parametrize("wide", [False, True])
@pytest.mark.parametrize("front", [False, True])
def test_late_audio_jumps_over_payload_and_reads_only_index_fields(wide, front):
    data = _movie(wide=wide, front=front)

    class Reader(BytesIO):
        total = 0

        def read(self, size=-1):
            assert 0 < size <= 8
            self.total += size
            return super().read(size)

    stream = Reader(data)
    assert late_audio_duration(stream, len(data)) == 3.0
    assert stream.total < 1024


@pytest.mark.parametrize("options", [
    {"gap": 65536}, {"gap": 90000, "first": 90000}, {"gap": 130000},
    {"codec": b"encv"}, {"extra": _box(b"mvex")}, {"extra": _box(b"pssh")},
    {"extra": _box(b"free") * 260},
])
def test_ordinary_or_ambiguous_layout_is_ineligible(options):
    data = _movie(**options)
    assert late_audio_duration(BytesIO(data), len(data)) is None


def _header():
    timeline = dict(start_time="0.000", start_pts=0, duration="3.000")
    return {
        "format": {"format_name": "mov,mp4"},
        "streams": [
            dict(codec_type="video", codec_name="h264", codec_tag_string="avc1", width=3840, height=2160,
                 color_transfer="bt709", sample_aspect_ratio="1:1", extradata_size=43, **timeline),
            dict(codec_type="audio", codec_name="pcm_s24le", channels=2, sample_rate=48000, **timeline),
        ],
    }


def test_fast_policy_for_edited_file_shared_between_workflows_and_versioned(tmp_path, monkeypatch):
    path = tmp_path / "edited.mov"
    path.write_bytes(_movie())
    probe = Mock(return_value=_header())
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    edit = Mock()
    edit.describe_adjustments.return_value = EditRenderingState(
        sidecar_exists=True, raw_adjustments={}, resolved_adjustments={"Exposure": 0.4},
        adjusted_preview=True, has_visible_edits=True, trim_range_ms=(750, 2500), effective_duration_sec=1.75,
    )
    service = VideoPreparationService(metadata=FileVideoMetadataService(), edit=edit)
    request = VideoPreparationRequest("a", path, path, try_fast_open=True)
    observed = []
    preview = service.prepare(request)
    playback = service.prepare(replace(request, allow_qt_metadata_fallback=True, duration_hint=3.1),
                               on_source_resolved=observed.append)
    assert observed[0].open_policy == playback.open_policy == preview.open_policy
    assert playback.open_policy.audio_tracks == 1
    assert playback.open_policy.probe_bytes == 65536
    assert playback.open_policy.natural_zero_start
    assert playback.source_revision == FileRevision.from_stat(path.stat())
    assert playback.trim_range_ms == (750, 2500) and playback.render_adjustments() == {"Exposure": 0.4}
    assert [call.kwargs["duration_hint"] for call in edit.describe_adjustments.call_args_list] == [3.0, 3.1]
    probe.assert_called_once_with(path.resolve(), find_stream_info=False)
    path.write_bytes(_movie(gap=40000))
    assert service.prepare(request).open_policy is None
    assert probe.call_count == 2 and probe.call_args.kwargs == {}


@pytest.mark.parametrize("invalid", ["short_track", "codec", "rotation", "hdr", "missing_audio", "offset"])
def test_insufficient_header_uses_full_probe(tmp_path, monkeypatch, invalid):
    path = tmp_path / "raw.mp4"
    path.write_bytes(_movie())
    header = _header()
    video, audio = header["streams"]
    if invalid == "short_track":
        audio["duration"] = "1.5"
    elif invalid == "codec":
        video.pop("extradata_size")
    elif invalid == "rotation":
        video["side_data_list"] = [{"side_data_type": "Display Matrix"}]
    elif invalid == "hdr":
        video["color_transfer"] = "smpte2084"
    elif invalid == "missing_audio":
        header["streams"].pop()
    else:
        audio["start_pts"] = 100
    probe = Mock(side_effect=[header, _header()])
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    service = VideoPreparationService(metadata=FileVideoMetadataService(), edit=None)
    result = service.prepare(VideoPreparationRequest("a", path, path, try_fast_open=True))
    assert result.open_policy is None
    assert [call.kwargs for call in probe.call_args_list] == [{"find_stream_info": False}, {}]


def test_indexed_facts_require_matching_version_and_still_check_layout(tmp_path, monkeypatch):
    path = tmp_path / "indexed.mov"
    path.write_bytes(_movie())
    ffmpeg.remember_indexed_video_facts(path, FileRevision.from_stat(path.stat()), _header())
    monkeypatch.setattr(ffmpeg, "probe_media", Mock(side_effect=AssertionError("redundant ffprobe")))
    service = VideoPreparationService(metadata=FileVideoMetadataService(), edit=None)
    request = VideoPreparationRequest("a", path, path, try_fast_open=True)
    assert service.prepare(request).open_policy is not None


def test_failed_version_does_not_repeat_lightweight_probe(tmp_path, monkeypatch):
    path = tmp_path / "late.mov"
    path.write_bytes(_movie())
    revision = FileRevision.from_stat(path.stat())
    probe = Mock(return_value=_header())
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    service = VideoPreparationService(metadata=FileVideoMetadataService(), edit=None)
    request = VideoPreparationRequest(
        "a", path, path, try_fast_open=True, fast_open_exclusions=frozenset({(path.resolve(), revision)}),
    )
    assert service.prepare(request).open_policy is None
    probe.assert_called_once_with(path.resolve())
    path.write_bytes(_movie(wide=True))
    assert service.prepare(request).open_policy is not None
    assert probe.call_args.kwargs == {"find_stream_info": False}


def test_missing_original_is_distinct_from_missing_sidecar_during_deferred_open(tmp_path, monkeypatch):
    path = tmp_path / "missing.mov"
    edit = Mock()
    edit.describe_adjustments.side_effect = FileNotFoundError("missing sidecar")
    service = VideoPreparationService(metadata=FileVideoMetadataService(), edit=edit)
    request = VideoPreparationRequest("a", path, path, try_fast_open=True, allow_qt_metadata_fallback=True)
    resolved = Mock()
    with pytest.raises(AssetNotFoundError):
        service.prepare(request, on_source_resolved=resolved)
    resolved.assert_not_called()
    edit.describe_adjustments.assert_not_called()

    path.write_bytes(_movie())
    monkeypatch.setattr(ffmpeg, "probe_media", Mock(return_value=_header()))
    with pytest.raises(FileNotFoundError, match="missing sidecar"):
        service.prepare(request, on_source_resolved=resolved)


@pytest.mark.parametrize("reason", ["disabled", "live", "cancel", "offline", "ordinary", "failed"])
def test_hover_never_falls_through_to_full_probe_or_sidecar(tmp_path, monkeypatch, reason):
    path = tmp_path / "source.mov"
    path.write_bytes(_movie(gap=1024 if reason == "ordinary" else 90000))
    metadata = FileVideoMetadataService()
    monkeypatch.setattr(metadata, "can_preload", lambda path: reason != "offline")
    probe = Mock(side_effect=AssertionError("unexpected external probe"))
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    exclusions = frozenset({(path.resolve(), FileRevision.from_stat(path.stat()))})
    request = VideoPreparationRequest(
        "video", path, path, is_live=reason == "live", try_fast_open=reason != "disabled",
        fast_open_exclusions=exclusions if reason == "failed" else frozenset(),
    )
    edit = Mock()
    service = VideoPreparationService(metadata=metadata, edit=edit)
    assert service.resolve_fast_source(request, cancelled=lambda: reason == "cancel") is None
    edit.describe_adjustments.assert_not_called()
    probe.assert_not_called()


def test_hover_and_press_share_inflight_header_but_not_edits(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    path = tmp_path / "shared.mov"
    path.write_bytes(_movie())
    metadata = FileVideoMetadataService()
    monkeypatch.setattr(metadata, "can_preload", lambda path: True)
    started, release = Event(), Event()

    def header(*args, **kwargs):
        started.set()
        assert release.wait(5)
        return _header()

    probe = Mock(side_effect=header)
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    service = VideoPreparationService(metadata=metadata, edit=None)
    request = VideoPreparationRequest("video", path, path, try_fast_open=True)
    with ThreadPoolExecutor(2) as pool:
        hover = pool.submit(service.resolve_fast_source, request, cancelled=lambda: False)
        assert started.wait(5)
        press = pool.submit(service.prepare, request)
        release.set()
        assert hover.result().open_policy == press.result().open_policy
    probe.assert_called_once_with(path.resolve(), find_stream_info=False)
    path.write_bytes(_movie(gap=8000))
    assert service.resolve_fast_source(request, cancelled=lambda: False) is None


@pytest.mark.parametrize("drive, attributes, allowed", [
    (3, 0x20, True), (3, 0x400, True), (4, 0, False),
    (3, 0x1000, False), (3, 0x40000, False), (3, 0x400000, False), (3, 0x10, False),
])
def test_windows_residency_checks_directory_entry_before_open(monkeypatch, drive, attributes, allowed):
    import ctypes
    from pathlib import PureWindowsPath
    from types import SimpleNamespace
    from iPhoto.infrastructure.services import video_metadata_service as adapter

    def find(path, data):
        data._obj.dwFileAttributes = attributes
        return 42

    kernel = Mock()
    kernel.GetDriveTypeW.return_value = drive
    kernel.FindFirstFileW.side_effect = find
    monkeypatch.setattr(adapter, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "WinDLL", Mock(return_value=kernel), raising=False)
    assert not FileVideoMetadataService.can_preload(PureWindowsPath("//server/share/source.mov"))
    kernel.GetDriveTypeW.assert_not_called()
    assert FileVideoMetadataService.can_preload(PureWindowsPath("C:/sync/source.mov")) is allowed
    if drive == 3:
        kernel.FindClose.assert_called_once_with(42)
    else:
        kernel.FindFirstFileW.assert_not_called()


def test_hover_rejects_replacement_during_probe(tmp_path, monkeypatch):
    path = tmp_path / "replaced.mov"
    path.write_bytes(_movie())
    metadata = FileVideoMetadataService()
    monkeypatch.setattr(metadata, "can_preload", lambda path: True)
    def replace_file(*args, **kwargs):
        path.write_bytes(b"replacement")
        return _header()
    monkeypatch.setattr(ffmpeg, "probe_media", replace_file)
    service = VideoPreparationService(metadata=metadata, edit=None)
    request = VideoPreparationRequest("video", path, path, try_fast_open=True)
    assert service.resolve_fast_source(request, cancelled=lambda: False) is None
