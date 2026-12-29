from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from dataclasses import replace
from struct import pack
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from iPhoto.application.ports import EditRenderingState
from iPhoto.application.services.video_preparation_service import (
    VideoPreparationDeferred,
    VideoPreparationRequest,
    VideoPreparationService,
)
from iPhoto.application.services.foreground_activity import ForegroundActivity
from iPhoto.core.video_metadata import video_metadata_from_probe
from iPhoto.domain.video_metadata import FileRevision, VideoMetadata
from iPhoto.errors import ExternalToolError
from iPhoto.infrastructure.services.video_metadata_service import FileVideoMetadataService
from iPhoto.bootstrap.library_edit_service import LibraryEditService
from iPhoto.bootstrap.library_session import create_headless_library_session
from iPhoto.utils import ffmpeg


def _edit_state(**kwargs):
    values = dict(
        sidecar_exists=True,
        raw_adjustments={"Crop_Rotate90": 1},
        resolved_adjustments={"Crop_Rotate90": 1},
        adjusted_preview=False,
        has_visible_edits=True,
        trim_range_ms=(100, 800),
        effective_duration_sec=0.7,
    )
    values.update(kwargs)
    return EditRenderingState(**values)


def _avc_header(**changes):
    tracks = [{
        "codec_type": "video", "codec_name": "h264", "codec_tag_string": "avc1",
        "width": 3840, "height": 2160, "sample_aspect_ratio": "1:1",
        "color_transfer": "bt709", "duration": "29.21",
        **changes,
    }, {"codec_type": "audio"}]
    return {"format": {"format_name": "mov,mp4", "duration": "29.22"}, "streams": tracks}


@pytest.mark.parametrize("reason", ["directory_entry", "identity", "resolved_target"])
@pytest.mark.parametrize("live", [False, True])
def test_speculative_press_defers_nonresident_media_before_any_probe(tmp_path, reason, live):
    motion = tmp_path / "source.mov"
    target = tmp_path / "target.mov" if reason == "resolved_target" else motion
    revision = FileRevision(12, 20, 33, 1, 2)
    metadata, edit = Mock(), Mock()
    metadata.can_preload.side_effect = lambda path: path == motion and reason != "directory_entry"
    metadata.identify_source.return_value = (target, revision, reason != "identity")
    service = VideoPreparationService(
        edit=edit, metadata=metadata, live_partner=lambda *_: {"rel": motion.name}, library_root=tmp_path,
    )
    request = VideoPreparationRequest(
        "video", motion.with_suffix(".heic") if live else motion, None if live else motion,
        is_live=live, speculative=True, try_fast_open=True,
    )
    resolved = Mock()
    with pytest.raises(VideoPreparationDeferred):
        service.prepare(request, on_source_resolved=resolved)
    if reason == "directory_entry":
        metadata.identify_source.assert_not_called()
    metadata.fast_open_metadata.assert_not_called()
    metadata.prepare_resolved.assert_not_called()
    edit.describe_adjustments.assert_not_called()
    resolved.assert_not_called()


@pytest.mark.parametrize("reason", ["remote_volume", "offline_file", "remote_target"])
@pytest.mark.parametrize("route", ["detail", "preview", "preview_header"])
def test_confirmed_nonlocal_source_uses_only_ordinary_probing(tmp_path, reason, route):
    path = tmp_path / "source.mov"
    target = tmp_path / "target.mov" if reason == "remote_target" else path
    revision = FileRevision(12, 20, 33, 1, 2)
    metadata = Mock()
    metadata.can_preload.side_effect = lambda candidate: candidate == path and reason != "remote_volume"
    metadata.identify_source.return_value = (target, revision, reason != "offline_file")
    metadata.prepare_resolved.return_value = VideoMetadata(90, 100, 50, duration_sec=2.0)
    service = VideoPreparationService(edit=None, metadata=metadata)
    request = VideoPreparationRequest(
        "video", path, path, allow_qt_metadata_fallback=route == "detail",
        try_fast_open=route != "preview_header", try_limited_preview_probe=route == "preview",
        prefer_preview_header=route == "preview_header",
    )
    early = Mock()
    prepared = service.prepare(request, on_source_resolved=None if route == "preview_header" else early)
    assert prepared.metadata.display_size == (50, 100)
    assert prepared.open_policy is None and not prepared.preview_header_verified
    metadata.prepare_resolved.assert_called_once()
    metadata.fast_open_metadata.assert_not_called()
    metadata.prepare_preview_header.assert_not_called()
    metadata.supports_limited_preview_probe.assert_not_called()
    early.assert_not_called()


@pytest.mark.parametrize("filesystem, allowed", [(b"apfs", True), (b"nfs4", False), (b"smbfs", False)])
def test_speculative_press_checks_unix_volume(tmp_path, monkeypatch, filesystem, allowed):
    from PySide6 import QtCore
    from iPhoto.infrastructure.services import video_metadata_service

    volume = Mock()
    volume.isReady.return_value = True
    volume.fileSystemType.return_value = filesystem
    monkeypatch.setattr(video_metadata_service, "sys", SimpleNamespace(platform="darwin"))
    monkeypatch.setattr(QtCore, "QStorageInfo", Mock(return_value=volume))
    assert FileVideoMetadataService.can_preload(tmp_path / "clip.mov") is allowed


def test_preview_header_cache_is_versioned_and_kept_out_of_full_probes(tmp_path, monkeypatch):
    path = tmp_path / "source.mov"
    path.write_bytes(b"first version")
    probe = Mock(return_value=_avc_header(side_data_list=[{
        "side_data_type": "Display Matrix", "rotation": -90,
    }]))
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    service = VideoPreparationService(edit=None, metadata=FileVideoMetadataService())
    request = VideoPreparationRequest("source", path, path, prefer_preview_header=True)

    result = service.prepare(request)
    assert result.preview_header_verified and result.metadata.display_size == (2160, 3840)
    assert service.prepare(request) == result
    assert not service.prepare(replace(request, prefer_preview_header=False)).preview_header_verified
    path.write_bytes(b"a different file version")
    assert service.prepare(request).preview_header_verified
    assert [call.kwargs for call in probe.call_args_list] == [
        {"find_stream_info": False}, {}, {"find_stream_info": False},
    ]


@pytest.mark.parametrize("reason", ["missing_transfer", "unknown_rotation", "multiple_tracks", "sidecar", "live"])
def test_preview_uses_full_probe_for_unverified_headers_and_nonraw_requests(tmp_path, monkeypatch, reason):
    path = tmp_path / "source.mov"
    path.touch()
    header = _avc_header()
    if reason == "missing_transfer":
        header["streams"][0].pop("color_transfer")
    elif reason == "unknown_rotation":
        header["streams"][0]["side_data_list"] = [{"side_data_type": "Display Matrix"}]
    elif reason == "multiple_tracks":
        header["streams"].append(dict(header["streams"][0]))
    edit = SimpleNamespace(
        sidecar_exists=Mock(return_value=reason == "sidecar"),
        describe_adjustments=Mock(return_value=_edit_state(sidecar_exists=reason == "sidecar")),
    )
    probe = Mock(side_effect=lambda path, *, find_stream_info=True: _avc_header() if find_stream_info else header)
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    service = VideoPreparationService(edit=edit, metadata=FileVideoMetadataService())
    request = VideoPreparationRequest("source", path, path, is_live=reason == "live", prefer_preview_header=True)

    assert not service.prepare(request).preview_header_verified
    expected = [{}] if reason in {"sidecar", "live"} else [{"find_stream_info": False}, {}]
    assert [call.kwargs for call in probe.call_args_list] == expected


def test_sidecar_appearing_during_header_probe_reloads_full_duration(tmp_path, monkeypatch):
    path = tmp_path / "source.mov"
    path.touch()
    header = _avc_header()
    del header["format"]["duration"]
    probe = Mock(side_effect=lambda path, *, find_stream_info=True: _avc_header() if find_stream_info else header)
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    edit = SimpleNamespace(
        sidecar_exists=Mock(return_value=False),
        describe_adjustments=Mock(return_value=_edit_state()),
    )
    service = VideoPreparationService(edit=edit, metadata=FileVideoMetadataService())

    result = service.prepare(VideoPreparationRequest("source", path, path, prefer_preview_header=True))

    assert not result.preview_header_verified
    assert result.metadata.duration_sec == 29.22
    assert [call.kwargs["duration_hint"] for call in edit.describe_adjustments.call_args_list] == [29.21, 29.22]


def test_live_uses_motion_facts_still_sidecar_and_motion_duration(tmp_path):
    still, motion = tmp_path / "still.heic", tmp_path / "motion.mov"
    metadata = Mock()
    revision = FileRevision(42, 900, 901, 1, 2)
    metadata.identify_source.return_value = (motion, revision, True)
    metadata.prepare_resolved.return_value = VideoMetadata(90, 1920, 1080, False, 2.0)
    edit = Mock()
    edit.describe_adjustments.return_value = _edit_state()
    service = VideoPreparationService(
        edit=edit,
        metadata=metadata,
        live_partner=lambda *_: {"rel": "motion.mov"},
        library_root=tmp_path,
    )
    prepared = service.prepare(
        VideoPreparationRequest("live", still, None, True, {"w": 100, "h": 200, "dur": 99})
    )
    assert metadata.prepare_resolved.call_args.args == (motion, revision, {})
    assert metadata.prepare_resolved.call_args.kwargs["cancelled"]() is False
    assert prepared.source_revision == revision
    edit.describe_adjustments.assert_called_once_with(
        still, duration_hint=2.0, include_source_revision=True
    )
    assert prepared.metadata.display_size == (1080, 1920)
    assert prepared.media_path == motion
    assert prepared.adjustments["Crop_Rotate90"] == 1
    assert prepared.trim_range_ms == (100, 800)
    assert not prepared.raster_safe
    with pytest.raises(TypeError):
        prepared.adjustments["Crop_Rotate90"] = 0


@pytest.mark.parametrize("detail", [False, True])
@pytest.mark.parametrize("symlink", [False, True], ids=["copy", "symlink"])
def test_duplicate_live_stills_keep_their_own_motion_partner(
    tmp_path, monkeypatch, detail, symlink,
):
    root = tmp_path.resolve()
    session = create_headless_library_session(root)
    monkeypatch.setattr(ffmpeg, "probe_media", lambda _: _avc_header())
    try:
        rows = []
        for album in ("first", "second"):
            (root / album).mkdir()
            still, motion = f"{album}/clip.jpg", f"{album}/clip.mov"
            if symlink and album == "second":
                try:
                    (root / still).symlink_to(root / "first/clip.jpg")
                except OSError as exc:
                    pytest.skip(f"Cannot create a file symlink on this host: {exc}")
            else:
                (root / still).write_bytes(b"identical still")
            (root / motion).write_bytes(album.encode())
            rows.extend([
                dict(id="same-id", rel=still, live_partner_rel=motion, live_role=0, media_type=0),
                dict(id=album, rel=motion, live_partner_rel=still, live_role=1, media_type=1),
            ])
        session.assets.append_rows(rows)
        service = session.media_preparation
        for album in ("first", "second"):
            motion = root / album / "clip.mov"
            request = VideoPreparationRequest(
                "same-id", motion.with_suffix(".jpg"), motion, is_live=True,
                allow_qt_metadata_fallback=detail,
            )
            prepared = service.prepare(request)
            assert prepared.media_path == motion
            service.verify_source(request, prepared, cancelled=lambda: False)

        # A surviving copy cannot stand in for the one that lost its partner.
        session.assets.apply_live_role_updates_for_prefix("second", [])
        with pytest.raises(FileNotFoundError):
            service.verify_source(request, prepared, cancelled=lambda: False)
    finally:
        session.shutdown()


@pytest.mark.parametrize("early", [False, True])
def test_resolved_live_source_precedes_probe_and_rechecks_authoritative_pair(tmp_path, monkeypatch, early):
    still, motion = tmp_path / "still.heic", tmp_path / "motion.mov"
    motion.write_bytes(b"video")
    paired = {"rel": motion.name}
    observed = []

    def probe(path):
        assert path == motion
        if early:
            assert observed[-1].media_path == motion
        return _avc_header()

    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    service = VideoPreparationService(
        edit=None, metadata=FileVideoMetadataService(), live_partner=lambda *_: paired, library_root=tmp_path,
    )
    request = VideoPreparationRequest("live", still, tmp_path / "stale.mov", is_live=True)
    prepared = service.prepare(request, on_source_resolved=observed.append if early else None)
    assert prepared.source_revision == FileRevision.from_stat(motion.stat())
    if early:
        assert observed[0].adjustment_path == still
        assert prepared.source_revision == observed[0].revision
    paired.clear()
    with pytest.raises(FileNotFoundError):
        service.verify_source(request, prepared, cancelled=lambda: False)


@pytest.mark.parametrize("change", ["partner", "source", "sidecar"])
@pytest.mark.parametrize("detail", [False, True])
def test_ordinary_prepare_rechecks_versions_after_edit_read(tmp_path, monkeypatch, change, detail):
    still, motion = tmp_path / "still.heic", tmp_path / "motion.mov"
    motion.write_bytes(b"video")
    other = tmp_path / "other.mov"
    other.write_bytes(b"other")
    partner = {"rel": motion.name}
    edit = LibraryEditService(tmp_path)
    describe = edit.describe_adjustments

    def change_during_read(*args, **kwargs):
        state = describe(*args, **kwargs)
        if change == "partner":
            partner["rel"] = other.name
        elif change == "source":
            other.replace(motion)
        else:
            edit.write_adjustments(still, {"Exposure": 0.4})
        return state

    monkeypatch.setattr(ffmpeg, "probe_media", lambda _: _avc_header())
    monkeypatch.setattr(edit, "describe_adjustments", change_during_read)
    service = VideoPreparationService(
        edit=edit, metadata=FileVideoMetadataService(), live_partner=lambda *_: partner, library_root=tmp_path,
    )
    request = VideoPreparationRequest("live", still, motion, is_live=True, allow_qt_metadata_fallback=detail)
    with pytest.raises(OSError, match="sidecar changed" if change == "sidecar" else "source changed"):
        service.prepare(request)


def test_post_open_verification_rejects_replaced_source_and_new_sidecar(tmp_path, monkeypatch):
    path = tmp_path / "clip.mov"
    path.write_bytes(b"video")
    sidecar_path = path.with_suffix(".ipo")
    edit = Mock()
    edit.describe_adjustments.return_value = _edit_state(sidecar_path=sidecar_path, sidecar_exists=False)
    monkeypatch.setattr(ffmpeg, "probe_media", lambda _: _avc_header())
    service = VideoPreparationService(edit=edit, metadata=FileVideoMetadataService())
    request = VideoPreparationRequest("clip", path, path)
    prepared = service.prepare(request, on_source_resolved=lambda _: None)
    sidecar_path.write_text("{}")
    with pytest.raises(OSError, match="sidecar changed"):
        service.verify_source(request, prepared, cancelled=lambda: False)
    replacement = tmp_path / "replacement.mov"
    replacement.write_bytes(b"video")
    import os
    os.utime(replacement, ns=(path.stat().st_atime_ns, path.stat().st_mtime_ns))
    replacement.replace(path)
    with pytest.raises(OSError, match="source changed"):
        service.verify_source(request, prepared, cancelled=lambda: False)


def test_limited_probe_requires_versioned_index_facts_and_front_moov(tmp_path):
    path = tmp_path / "clip.mov"
    facts = _avc_header(start_pts=0, start_time="0", pix_fmt="yuv420p", profile="High")
    facts["format"]["start_time"] = "0"
    ftyp = pack(">I4s", 8, b"ftyp")
    moov = pack(">I4s", 8, b"moov")
    mdat = pack(">I4s", 8, b"mdat")
    path.write_bytes(ftyp + moov + mdat)
    adapter = FileVideoMetadataService()
    original = FileRevision.from_stat(path.stat())
    assert not adapter.supports_limited_preview_probe(path, original)
    ffmpeg.remember_indexed_video_facts(path, original, facts)
    assert adapter.supports_limited_preview_probe(path, original)
    path.write_bytes(ftyp + mdat + moov + b"changed")
    changed = FileRevision.from_stat(path.stat())
    assert not adapter.supports_limited_preview_probe(path, changed)
    ffmpeg.remember_indexed_video_facts(path, changed, facts)
    assert not adapter.supports_limited_preview_probe(path, changed)


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_preparation_preserves_container_rotation_and_linux_hint(rotation, tmp_path):
    adapter = Mock()
    adapter.identify_source.return_value = (tmp_path / "v.mov", FileRevision(10, 20, 30, 1, 2), True)
    adapter.prepare_resolved.return_value = VideoMetadata(rotation, 1920, 1080, rotation == 180, 1)
    result = VideoPreparationService(edit=None, metadata=adapter).prepare(
        VideoPreparationRequest("a", tmp_path / "v.mov", tmp_path / "v.mov")
    )
    assert result.metadata.rotation_cw == rotation
    assert result.metadata.linux_180_hint == (rotation == 180)


def test_source_replacement_invalidates_rotation_and_failures_are_retryable(tmp_path, monkeypatch):
    path = tmp_path / "v.mov"
    path.write_bytes(b"a")
    calls = []

    def probe(_):
        calls.append(1)
        if len(calls) == 1:
            raise ffmpeg.ExternalToolError("temporary failure")
        return {
            "streams": [
                {
                    "codec_type": "video",
                    "width": 1920,
                    "height": 1080,
                    "side_data_list": [
                        {
                            "side_data_type": "Display Matrix",
                            "rotation": -90 if len(calls) == 2 else 180,
                        }
                    ],
                }
            ]
        }

    ffmpeg._probe_video_rotation_info_cached.cache_clear()
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    adapter = FileVideoMetadataService()
    with pytest.raises(ffmpeg.ExternalToolError):
        adapter.prepare(path, {})
    assert adapter.prepare(path, {})[3].rotation_cw == 90
    assert adapter.prepare(path, {})[3].rotation_cw == 90
    path.write_bytes(b"ab")
    assert adapter.prepare(path, {})[3].rotation_cw == 180
    assert len(calls) == 3


def test_waiting_probe_does_not_block_thumbnail_reader_behind_gps_writer(tmp_path, monkeypatch):
    path = tmp_path / "clip.mov"
    path.touch()
    access = ffmpeg.media_access
    lock = access._lock_for(path)
    writer_waiting, probe_waiting = Event(), Event()
    wait = lock._condition.wait

    def observe_wait(timeout=None):
        (probe_waiting if writer_waiting.is_set() else writer_waiting).set()
        return wait(timeout)

    def write_gps():
        with access.write(path):
            pass

    monkeypatch.setattr(lock._condition, "wait", observe_wait)
    monkeypatch.setattr(ffmpeg, "_run_command", Mock(return_value=SimpleNamespace(
        returncode=0, stdout=b'{"streams":[{"codec_type":"video","width":160,"height":90}]}',
    )))
    with ThreadPoolExecutor(2) as pool:
        with access.read(path):  # The thumbnail fallback still owns its read.
            writer = pool.submit(write_gps)
            assert writer_waiting.wait(2)
            probe = pool.submit(ffmpeg.probe_video_metadata, path)
            assert probe_waiting.wait(2)
            # Check ordering before making the nested call so a regression
            # fails the assertion instead of hanging the test suite.
            assert ffmpeg._probe_video_rotation_cache_key(path) not in ffmpeg._PROBE_INFLIGHT
            assert ffmpeg.probe_video_rotation_info(path) == (0, 160, 90, False)
        writer.result(timeout=2)
        assert probe.result(timeout=2).raw_width == 160


def test_concurrent_same_version_probe_runs_once(tmp_path, monkeypatch):
    path = tmp_path / "v.mov"
    path.write_bytes(b"a")
    entered, finish = Event(), Event()
    calls = []

    def probe(_):
        calls.append(1)
        entered.set()
        assert finish.wait(3)
        return {"streams": [{"codec_type": "video", "width": 1920, "height": 1080}]}

    ffmpeg._probe_video_rotation_info_cached.cache_clear()
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(ffmpeg.probe_video_metadata, path)
        assert entered.wait(1)
        second = pool.submit(ffmpeg.probe_video_metadata, path)
        finish.set()
        assert first.result() == second.result()
    assert len(calls) == 1
    assert not ffmpeg._PROBE_INFLIGHT


def test_unknown_rotation_never_becomes_a_successful_zero(tmp_path, monkeypatch):
    path = tmp_path / "v.mov"
    path.write_bytes(b"a")
    ffmpeg._probe_video_rotation_info_cached.cache_clear()
    monkeypatch.setattr(ffmpeg, "probe_media", lambda _: {"streams": []})
    with pytest.raises(ValueError):
        FileVideoMetadataService().prepare(path, {})
    assert ffmpeg._probe_video_rotation_info_cached.cache_info().currsize == 0


def test_edit_revision_changes_without_reprobing_source(tmp_path, monkeypatch):
    path = tmp_path / "v.mov"
    path.write_bytes(b"a")
    monkeypatch.setattr(
        ffmpeg,
        "probe_media",
        lambda _: {
            "streams": [{"codec_type": "video", "width": 1920, "height": 1080, "duration": 2}]
        },
    )
    service = VideoPreparationService(
        edit=LibraryEditService(tmp_path), metadata=FileVideoMetadataService()
    )
    request = VideoPreparationRequest("v", path, path)
    first = service.prepare(request)
    service._edit.write_adjustments(path, {"Exposure": 0.5})
    second = service.prepare(request)
    assert first.sidecar_revision != second.sidecar_revision
    assert second.adjusted_preview
    assert second.adjustments["Exposure"] == 0.05
    assert (first.size_bytes, first.mtime_ns) == (second.size_bytes, second.mtime_ns)


def test_cancelled_and_closed_service_never_touches_ports(tmp_path):
    adapter = Mock()
    service = VideoPreparationService(edit=None, metadata=adapter)
    request = VideoPreparationRequest("a", tmp_path / "a.mov", tmp_path / "a.mov")
    with pytest.raises(InterruptedError):
        service.prepare(request, cancelled=lambda: True)
    service.close()
    with pytest.raises(InterruptedError):
        service.prepare(request)
    adapter.identify_source.assert_not_called()


def test_foreground_nested_release_cancel_and_shutdown():
    policy = ForegroundActivity()
    first, second = policy.acquire(), policy.acquire()
    first.close()
    first.close()
    assert policy.active
    assert not policy.wait_for_background(lambda: True)
    second.close()
    assert not policy.active
    assert policy.wait_for_background(lambda: False)
    lease = policy.acquire()
    policy.close()
    lease.close()
    assert not policy.wait_for_background(lambda: False)


def test_optional_probe_failure_preserves_detail_qt_frame_fallback(tmp_path, monkeypatch):
    path = tmp_path / "v.mov"
    path.write_bytes(b"a")
    ffmpeg._probe_video_rotation_info_cached.cache_clear()

    def fail(_):
        raise ffmpeg.ExternalToolError("ffprobe unavailable")

    monkeypatch.setattr(ffmpeg, "probe_media", fail)
    service = VideoPreparationService(edit=None, metadata=FileVideoMetadataService())
    request = VideoPreparationRequest("v", path, path, allow_qt_metadata_fallback=True)
    result = service.prepare(request)
    assert result.metadata.rotation_cw is None
    assert result.metadata.raw_width == 0
    assert not result.raster_safe
    with pytest.raises(ffmpeg.ExternalToolError):
        service.prepare(VideoPreparationRequest("v", path, path))


def test_detail_restore_duration_remains_authoritative_for_trim(tmp_path):
    metadata = Mock()
    metadata.identify_source.return_value = (tmp_path / "v.mov", FileRevision(10, 20, 30, 1, 2), True)
    metadata.prepare_resolved.return_value = VideoMetadata(0, 1920, 1080, False, 12)
    edit = Mock()
    edit.describe_adjustments.return_value = _edit_state()
    service = VideoPreparationService(edit=edit, metadata=metadata)
    service.prepare(
        VideoPreparationRequest("v", tmp_path / "v.mov", tmp_path / "v.mov", duration_hint=10)
    )
    assert edit.describe_adjustments.call_args.kwargs["duration_hint"] == 10


def test_nested_edit_values_are_immutable_but_render_copy_retains_curve_shape(tmp_path):
    from iPhoto.application.services.video_preparation_service import PreparedVideo

    values = {"Curves": {"points": [[0.0, 0.0], [1.0, 1.0]]}}
    prepared = PreparedVideo(
        "v",
        tmp_path / "v.mov",
        tmp_path / "v.mov",
        1,
        2,
        VideoMetadata(0, 100, 100),
        values,
        None,
        True,
        True,
    )
    values["Curves"]["points"][1][1] = 0.5
    assert prepared.adjustments["Curves"]["points"][1][1] == 1.0
    render = prepared.render_adjustments()
    assert render["Curves"]["points"] == [[0.0, 0.0], [1.0, 1.0]]
    render["Curves"]["points"][0][0] = 0.2
    assert prepared.adjustments["Curves"]["points"][0][0] == 0.0


def test_cancelled_probe_subscriber_releases_its_worker_without_waiting_for_owner(
    tmp_path, monkeypatch
):
    path = tmp_path / "v.mov"
    path.write_bytes(b"a")
    entered, release, cancel = Event(), Event(), Event()

    def probe(_):
        entered.set()
        assert release.wait(3)
        return {"streams": [{"codec_type": "video", "width": 10, "height": 10}]}

    ffmpeg._probe_video_rotation_info_cached.cache_clear()
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    with ThreadPoolExecutor(2) as pool:
        owner = pool.submit(ffmpeg.probe_video_metadata, path)
        assert entered.wait(1)
        subscriber = pool.submit(ffmpeg.probe_video_metadata, path, cancelled=cancel.is_set)
        cancel.set()
        try:
            with pytest.raises(InterruptedError):
                subscriber.result(timeout=1)
            assert not owner.done()
        finally:
            release.set()
        assert owner.result().raw_width == 10
    assert not ffmpeg._PROBE_INFLIGHT


def test_cancelled_owner_does_not_kill_probe_needed_by_live_subscriber(tmp_path, monkeypatch):
    import time

    path = tmp_path / "v.mov"
    path.write_bytes(b"a")
    entered, check, confirmed, release, cancel = Event(), Event(), Event(), Event(), Event()
    calls = []

    def probe(_):
        calls.append(1)
        entered.set()
        assert check.wait(3)
        assert ffmpeg._PROBE_CONTEXT.cancelled() is False
        confirmed.set()
        assert release.wait(3)
        return {"streams": [{"codec_type": "video", "width": 10, "height": 10}]}

    ffmpeg._probe_video_rotation_info_cached.cache_clear()
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    with ThreadPoolExecutor(2) as pool:
        owner = pool.submit(ffmpeg.probe_video_metadata, path, cancelled=cancel.is_set)
        assert entered.wait(1)
        subscriber = pool.submit(ffmpeg.probe_video_metadata, path)
        deadline = time.monotonic() + 1
        while time.monotonic() < deadline:
            with ffmpeg._PROBE_LOCK:
                shared = any(users == 2 for _lock, users in ffmpeg._PROBE_INFLIGHT.values())
            if shared:
                break
            Event().wait(0.005)
        assert shared
        cancel.set()
        check.set()
        try:
            assert confirmed.wait(1)
        finally:
            release.set()
        with pytest.raises(InterruptedError):
            owner.result(timeout=2)
        assert subscriber.result(timeout=2).raw_width == 10
    assert len(calls) == 1 and not ffmpeg._PROBE_INFLIGHT


def test_same_size_replacement_with_preserved_mtime_invalidates_source_facts(tmp_path, monkeypatch):
    import os

    path = tmp_path / "v.mov"
    path.write_bytes(b"a")
    original = path.stat()
    calls = []

    def probe(_):
        calls.append(1)
        return {
            "streams": [
                {
                    "codec_type": "video",
                    "width": 10,
                    "height": 20,
                    "side_data_list": [
                        {
                            "side_data_type": "Display Matrix",
                            "rotation": -90 if len(calls) == 1 else 180,
                        }
                    ],
                }
            ]
        }

    ffmpeg._probe_video_rotation_info_cached.cache_clear()
    monkeypatch.setattr(ffmpeg, "probe_media", probe)
    adapter = FileVideoMetadataService()
    hints = {
        "bytes": 1,
        "source_mtime_ns": original.st_mtime_ns,
        "video_rotation_cw": 0,
        "video_linux_180_hint": False,
        "w": 10,
        "h": 20,
    }
    assert adapter.prepare(path, hints)[3].rotation_cw == 90
    replacement = tmp_path / "replacement.mov"
    replacement.write_bytes(b"b")
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    replacement.replace(path)
    assert (
        path.stat().st_size == original.st_size and path.stat().st_mtime_ns == original.st_mtime_ns
    )
    assert adapter.prepare(path, hints)[3].rotation_cw == 180
    assert len(calls) == 2


def test_live_motion_duration_uses_container_timeline_not_short_video_track():
    facts = video_metadata_from_probe(
        {
            "format": {"duration": "3.0"},
            "streams": [
                {"codec_type": "video", "width": 1920, "height": 1440, "duration": "1.166667"}
            ],
        }
    )
    assert facts.duration_sec == 3.0


def test_video_metadata_uses_default_motion_track():
    streams = [
        {"codec_type": "video", "width": 500, "height": 500,
         "disposition": {"attached_pic": 1, "default": 1}},
        {"codec_type": "video", "width": 128, "height": 72, "color_transfer": "bt709"},
        {"codec_type": "video", "width": 72, "height": 128, "color_transfer": "smpte2084",
         "disposition": {"default": 1}},
    ]

    facts = video_metadata_from_probe({"streams": streams})

    assert facts.display_size == (72, 128)
    assert facts.transfer == "smpte2084"
    assert video_metadata_from_probe({"streams": streams[:2]}).display_size == (128, 72)


@pytest.mark.parametrize("has_rotation_property", [True, False])
def test_missing_ffprobe_uses_versioned_pyav_display_matrix(tmp_path, monkeypatch, has_rotation_property):
    source = tmp_path / "rotated.mov"
    source.write_bytes(b"fixture")
    ffprobe = Mock(side_effect=ExternalToolError("ffprobe executable not found on PATH"))
    monkeypatch.setattr(ffmpeg, "probe_media", ffprobe)

    class DisplayMatrix(bytes):
        type = SimpleNamespace(name="DISPLAYMATRIX")

    matrix = DisplayMatrix(pack("=9i", 0, -65536, 0, 65536, 0, 0, 0, 0, 1 << 30))
    frame = SimpleNamespace(width=128, height=72, side_data=[matrix])
    if has_rotation_property:
        frame.rotation = 90
    cover = SimpleNamespace(disposition=0x401)
    alternate = SimpleNamespace(disposition=0)
    motion = SimpleNamespace(
        disposition=1, metadata={}, codec_context=SimpleNamespace(color_trc=1)
    )
    container = SimpleNamespace(
        streams=SimpleNamespace(video=[cover, alternate, motion]),
        duration=2_000_000, metadata={},
        demux=Mock(return_value=[SimpleNamespace(decode=lambda: [frame])]),
    )
    open_video = Mock(return_value=nullcontext(container))
    monkeypatch.setattr(ffmpeg, "av", SimpleNamespace(open=open_video, time_base=1_000_000))

    adapter = FileVideoMetadataService()
    facts = adapter.prepare(source, {})[3]
    assert adapter.prepare(source, {})[3] == facts

    assert facts == VideoMetadata(270, 128, 72, False, 2.0, "bt709")
    container.demux.assert_called_once_with(motion)
    open_video.assert_called_once()
    ffprobe.assert_called_once()
