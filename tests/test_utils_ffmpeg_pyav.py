
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
import pytest
from PIL import Image

from iPhoto.errors import ExternalToolTimeoutError
from iPhoto.utils import ffmpeg

def test_extract_frame_with_pyav_returns_none_when_av_missing(monkeypatch):
    """Ensure it returns None if av module is not present."""
    monkeypatch.setattr(ffmpeg, "av", None)
    result = ffmpeg.extract_frame_with_pyav(Path("video.mp4"))
    assert result is None


@pytest.mark.parametrize("has_default", [True, False])
@patch("iPhoto.utils.ffmpeg.av")
def test_extract_frame_uses_the_probed_motion_track(mock_av, tmp_path, monkeypatch, has_default):
    source = tmp_path / "multitrack.mp4"
    source.touch()
    tracks = [
        dict(codec_type="video", width=16, height=16, disposition={"default": 1, "attached_pic": 1}),
        dict(codec_type="video", width=0, height=0, disposition={"default": 1}),
        dict(codec_type="video", width=64, height=32),
        dict(codec_type="video", width=100, height=50, disposition={"default": int(has_default)},
             side_data_list=[{"side_data_type": "Display Matrix", "rotation": 90}]),
    ]
    monkeypatch.setattr(ffmpeg, "probe_media", lambda _: {"streams": tracks})
    container = mock_av.open.return_value.__enter__.return_value
    cover = SimpleNamespace(disposition=0x401)
    alternate = SimpleNamespace(disposition=0, time_base=1 / 25)
    main = SimpleNamespace(disposition=SimpleNamespace(value=int(has_default)), time_base=1 / 30)
    container.streams.video = [cover, SimpleNamespace(disposition=1, width=0, height=0), alternate, main]

    def decode(stream):
        size = (100, 50) if stream is main else (64, 32)
        return [SimpleNamespace(pts=30, to_image=lambda: Image.new("RGB", size))]

    container.decode.side_effect = decode
    result = ffmpeg.extract_frame_with_pyav(source, at=1)
    expected = main if has_default else alternate
    container.seek.assert_called_once_with(30 if has_default else 25, stream=expected)
    container.decode.assert_called_once_with(expected)
    assert result.size == ((50, 100) if has_default else (64, 32))


@patch("iPhoto.utils.ffmpeg.av")
def test_extract_frame_skips_a_cover_only_container(mock_av, tmp_path):
    container = mock_av.open.return_value.__enter__.return_value
    container.streams.video = [SimpleNamespace(disposition=0x401)]
    assert ffmpeg.extract_frame_with_pyav(tmp_path / "cover.mov") is None
    container.decode.assert_not_called()


@patch("iPhoto.utils.ffmpeg.av")
def test_extract_frame_with_pyav_opens_container(mock_av, tmp_path, monkeypatch):
    """Test that it opens the container and seeks."""
    video_path = tmp_path / "video.mp4"
    # Metadata probing owns a separate timeout and may reopen the container.
    monkeypatch.setattr(
        ffmpeg, "probe_video_rotation_info", lambda _source: (0, 100, 100, False)
    )

    # Mock container and stream
    mock_container = MagicMock()
    mock_av.open.return_value.__enter__.return_value = mock_container

    mock_stream = MagicMock()
    mock_stream.time_base = 1/30
    mock_container.streams.video = [mock_stream]

    # Mock frame
    mock_frame = MagicMock()
    mock_frame.pts = 30 # Matching target
    mock_image = Image.new("RGB", (100, 100))
    mock_frame.to_image.return_value = mock_image

    mock_container.decode.return_value = [mock_frame]

    # Call
    result = ffmpeg.extract_frame_with_pyav(video_path, at=1.0)

    # Assertions
    mock_av.open.assert_called_once_with(
        str(video_path),
        timeout=(
            ffmpeg._PYAV_FRAME_TIMEOUT_SECONDS,
            ffmpeg._PYAV_FRAME_TIMEOUT_SECONDS,
        ),
    )
    assert mock_container.seek.called
    assert result == mock_image

@patch("iPhoto.utils.ffmpeg.av")
def test_extract_frame_with_pyav_no_seek(mock_av, tmp_path):
    """Test extraction without seeking (first frame)."""
    video_path = tmp_path / "video.mp4"

    mock_container = MagicMock()
    mock_av.open.return_value.__enter__.return_value = mock_container

    mock_stream = MagicMock()
    mock_container.streams.video = [mock_stream]

    # Frame at 0
    mock_frame = MagicMock()
    mock_frame.pts = 0
    mock_image = Image.new("RGB", (100, 100))
    mock_frame.to_image.return_value = mock_image

    mock_container.decode.return_value = [mock_frame]

    # Call with at=None
    result = ffmpeg.extract_frame_with_pyav(video_path, at=None)

    assert result == mock_image
    assert not mock_container.seek.called


@patch("iPhoto.utils.ffmpeg.av")
def test_extract_frame_with_pyav_success_does_not_load_cv2(mock_av, monkeypatch, tmp_path):
    """A successful PyAV decode should not touch the OpenCV fallback."""
    video_path = tmp_path / "video.mp4"
    mock_container = MagicMock()
    mock_av.open.return_value.__enter__.return_value = mock_container
    mock_container.streams.video = [MagicMock()]
    mock_frame = MagicMock()
    mock_frame.pts = 0
    mock_image = Image.new("RGB", (100, 100))
    mock_frame.to_image.return_value = mock_image
    mock_container.decode.return_value = [mock_frame]
    monkeypatch.setattr(
        ffmpeg,
        "_load_cv2",
        lambda: pytest.fail("OpenCV should not load when PyAV succeeds"),
    )

    result = ffmpeg.extract_frame_with_pyav(video_path)

    assert result == mock_image

@patch("iPhoto.utils.ffmpeg.av")
def test_extract_frame_with_pyav_handles_scaling(mock_av, tmp_path):
    """Test scaling logic."""
    video_path = tmp_path / "video.mp4"

    mock_container = MagicMock()
    mock_av.open.return_value.__enter__.return_value = mock_container

    mock_stream = MagicMock()
    mock_container.streams.video = [mock_stream]

    # Original 1920x1080
    mock_frame = MagicMock()
    mock_frame.pts = 0
    mock_image = Image.new("RGB", (1920, 1080))
    mock_frame.to_image.return_value = mock_image

    mock_container.decode.return_value = [mock_frame]

    # Request scale to 320x240
    result = ffmpeg.extract_frame_with_pyav(video_path, scale=(320, 240))

    assert result is not None
    # 1920/320 = 6, 1080/240 = 4.5. Ratio is 4.5.
    # New width = 1920 / 6 -> 320? No logic is min(max_w/w, max_h/h)
    # Ratio = min(320/1920, 240/1080) = min(0.166, 0.222) = 0.166
    # New width = 1920 * 0.166 = 320
    # New height = 1080 * 0.166 = 180
    assert result.size == (320, 180)

@patch("iPhoto.utils.ffmpeg.av")
def test_extract_frame_with_pyav_handles_scaling_odd_dimensions(mock_av, tmp_path):
    """Test scaling logic ensures even dimensions matching ffmpeg logic."""
    video_path = tmp_path / "video.mp4"

    mock_container = MagicMock()
    mock_av.open.return_value.__enter__.return_value = mock_container
    mock_container.streams.video = [MagicMock()]

    # 100x100 source
    mock_frame = MagicMock()
    mock_frame.pts = 0
    mock_image = Image.new("RGB", (100, 100))
    mock_frame.to_image.return_value = mock_image

    mock_container.decode.return_value = [mock_frame]

    # Request scaling to 35x35
    # Ratio = 35/100 = 0.35.
    # New width = 100 * 0.35 = 35.
    # Logic: max(2, trunc(35/2)*2) = max(2, 17*2) = 34.
    result = ffmpeg.extract_frame_with_pyav(video_path, scale=(35, 35))

    assert result is not None
    assert result.size == (34, 34)

@patch("iPhoto.utils.ffmpeg.av")
def test_extract_frame_with_pyav_exception_returns_none(mock_av, tmp_path):
    """Test exception handling."""
    # Ensure av.FFmpegError is a real exception type so it can be caught
    mock_av.FFmpegError = Exception

    mock_av.open.side_effect = Exception("Boom")
    result = ffmpeg.extract_frame_with_pyav(tmp_path / "video.mp4")
    assert result is None


@patch("iPhoto.utils.ffmpeg.av")
def test_extract_frame_with_pyav_propagates_open_timeout(mock_av, tmp_path):
    """A PyAV I/O timeout is terminal for the frame request."""

    mock_av.open.side_effect = TimeoutError("timed out")

    with pytest.raises(ExternalToolTimeoutError, match="PyAV frame extraction timed out"):
        ffmpeg.extract_frame_with_pyav(tmp_path / "stalled.mp4")


@patch("iPhoto.utils.ffmpeg.av")
def test_extract_frame_with_pyav_enforces_total_decode_deadline(
    mock_av,
    monkeypatch,
    tmp_path,
):
    """Repeated successful reads cannot exceed the total decode deadline."""

    mock_container = MagicMock()
    mock_av.open.return_value.__enter__.return_value = mock_container
    mock_stream = MagicMock()
    mock_stream.time_base = 1 / 30
    mock_container.streams.video = [mock_stream]
    mock_frame = MagicMock(pts=0)
    mock_container.decode.return_value = [mock_frame]
    monkeypatch.setattr(
        ffmpeg.time,
        "monotonic",
        MagicMock(side_effect=[0.0, ffmpeg._PYAV_FRAME_TIMEOUT_SECONDS]),
    )

    with pytest.raises(ExternalToolTimeoutError, match="PyAV frame extraction timed out"):
        ffmpeg.extract_frame_with_pyav(tmp_path / "slow.mp4", at=1.0)


@patch("iPhoto.utils.ffmpeg.av")
def test_extract_frame_with_pyav_applies_display_rotation(mock_av, monkeypatch, tmp_path):
    """PyAV path should rotate frames using ffprobe display-matrix metadata."""
    video_path = tmp_path / "video.mp4"

    mock_container = MagicMock()
    mock_av.open.return_value.__enter__.return_value = mock_container
    mock_container.streams.video = [MagicMock()]

    mock_frame = MagicMock()
    mock_frame.pts = 0
    mock_frame.to_image.return_value = Image.new("RGB", (160, 90))
    mock_container.decode.return_value = [mock_frame]

    monkeypatch.setattr(
        ffmpeg,
        "probe_video_rotation_info",
        lambda src: (90, 160, 90, False) if src == video_path else (0, 0, 0, False),
    )

    result = ffmpeg.extract_frame_with_pyav(video_path, at=None)

    assert result is not None
    assert result.size == (90, 160)
