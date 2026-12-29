"""Lightweight wrappers around the ``ffmpeg`` toolchain."""

from __future__ import annotations

import json
import math
import os
import struct
import subprocess
import time
from collections import OrderedDict
from dataclasses import replace
from functools import lru_cache, partial
from threading import Lock, local
from contextlib import contextmanager

from ..core.video_metadata import fast_video_header, video_metadata_from_preview_header, video_metadata_from_probe
from .mov_layout import late_audio_duration
from ..domain.video_metadata import FileRevision, VideoMetadata
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Sequence, TYPE_CHECKING

from ..errors import ExternalToolError, ExternalToolTimeoutError
from .media_access import media_access

if TYPE_CHECKING:
    from PIL import Image

_FFMPEG_LOG_LEVEL = "error"
_FFPROBE_COMMAND_TIMEOUT_SECONDS = 15.0
_FFMPEG_FRAME_COMMAND_TIMEOUT_SECONDS = 30.0
_PYAV_FRAME_TIMEOUT_SECONDS = 30.0
_AV_DISPOSITION_DEFAULT = 1 << 0
_AV_DISPOSITION_ATTACHED_PICTURE = 1 << 10
_AV_COLOR_TRANSFERS = {
    1: "bt709",
    5: "bt470bg",
    6: "smpte170m",
    13: "iec61966-2-1",
    16: "smpte2084",
    18: "arib-std-b67",
}
_VideoProbeKey = tuple[str, int, int, int, int, int]
_LINUX_180_HINT_CACHE: dict[str, tuple[_VideoProbeKey, bool]] = {}
_PROBE_LOCK = Lock()
_PROBE_CONTEXT = local()
_PROBE_INFLIGHT: dict[_VideoProbeKey, tuple[Lock, int]] = {}
_INDEXED_VIDEO_FACTS: OrderedDict[_VideoProbeKey, VideoMetadata] = OrderedDict()
_OPTIONAL_MODULE_UNSET = object()
av: Any = _OPTIONAL_MODULE_UNSET
cv2: Any = _OPTIONAL_MODULE_UNSET


def _load_av() -> Any | None:
    """Import PyAV only when a PyAV-backed operation is actually requested."""

    global av
    if av is None:
        return None
    if av is not _OPTIONAL_MODULE_UNSET:
        return av
    try:  # pragma: no cover - optional dependency detection
        import av as imported_av  # type: ignore
    except Exception:  # pragma: no cover - PyAV not available or broken
        av = None
        return None
    av = imported_av
    return imported_av


def _load_cv2() -> Any | None:
    """Import OpenCV only when the ffmpeg subprocess fallback needs it."""

    global cv2
    if cv2 is None:
        return None
    if cv2 is not _OPTIONAL_MODULE_UNSET:
        return cv2
    try:  # pragma: no cover - optional dependency detection
        import cv2 as imported_cv2  # type: ignore
    except Exception:  # pragma: no cover - OpenCV not available or broken
        cv2 = None
        return None
    cv2 = imported_cv2
    return imported_cv2


def _run_cancellable_command(command, *, timeout_seconds, cancelled, startupinfo, creationflags):
    if cancelled():
        raise InterruptedError("Media probe cancelled")
    process = subprocess.Popen(
        list(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        startupinfo=startupinfo, creationflags=creationflags,
    )
    deadline = time.monotonic() + timeout_seconds
    try:
        while True:
            if cancelled():
                raise InterruptedError("Media probe cancelled")
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(list(command), timeout_seconds)
            try:
                stdout, stderr = process.communicate(timeout=min(.02, remaining))
                return subprocess.CompletedProcess(list(command), process.returncode, stdout, stderr)
            except subprocess.TimeoutExpired:
                continue
    finally:
        if process.poll() is None:
            process.kill()
        process.communicate()


def _run_command(
    command: Sequence[str],
    *,
    timeout_seconds: float,
    cancelled: Callable[[], bool] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Execute *command* and return the completed process."""

    # Define startupinfo to hide the window on Windows
    startupinfo = None
    if os.name == 'nt':
        startupinfo = subprocess.STARTUPINFO()
        startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        startupinfo.wShowWindow = subprocess.SW_HIDE

    try:
        if cancelled is not None:
            return _run_cancellable_command(
                command, timeout_seconds=timeout_seconds, cancelled=cancelled,
                startupinfo=startupinfo,
                creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0,
            )
        process = subprocess.run(
            list(command),
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            startupinfo=startupinfo,
            creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        tool_name = Path(command[0]).name if command else "external media tool"
        raise ExternalToolTimeoutError(
            f"{tool_name} timed out after {timeout_seconds:g} seconds"
        ) from exc
    except FileNotFoundError as exc:  # pragma: no cover - depends on environment
        tool_name = Path(command[0]).name if command else "External media tool"
        raise ExternalToolError(f"{tool_name} executable not found on PATH") from exc
    return process


def select_pyav_video_stream(streams: Sequence[Any]) -> Any | None:
    """Use the default motion track, falling back to the first non-cover track."""
    first = None
    for stream in streams:
        disposition = getattr(stream, "disposition", 0)
        flags = int(getattr(disposition, "value", disposition))
        if flags & _AV_DISPOSITION_ATTACHED_PICTURE:
            continue
        if getattr(stream, "width", None) == 0 or getattr(stream, "height", None) == 0:
            continue
        if flags & _AV_DISPOSITION_DEFAULT:
            return stream
        if first is None:
            first = stream
    return first


def extract_frame_with_pyav(
    source: Path,
    *,
    at: Optional[float] = None,
    scale: Optional[tuple[int, int]] = None,
) -> Optional["Image.Image"]:
    """Return a still frame extracted from *source* using PyAV.

    This method decodes directly to memory, avoiding process overhead.
    Returns a PIL Image on success, or ``None`` if PyAV is unavailable or
    decoding fails.

    Parameters
    ----------
    at : Optional[float], optional
        Timestamp in seconds at which to extract the frame. If not specified,
        the first frame is used.
    scale : Optional[tuple[int, int]], optional
        Optional tuple of (max_width, max_height) specifying the maximum
        dimensions for the output image. The aspect ratio is preserved and
        the image is resized to fit within the given box if necessary.
    """
    av_module = _load_av()
    if av_module is None:
        return None

    try:
        deadline = time.monotonic() + _PYAV_FRAME_TIMEOUT_SECONDS
        with av_module.open(
            str(source),
            timeout=(_PYAV_FRAME_TIMEOUT_SECONDS, _PYAV_FRAME_TIMEOUT_SECONDS),
        ) as container:
            stream = select_pyav_video_stream(container.streams.video)
            if stream is None:
                return None
            stream.thread_type = 'AUTO'  # Use multi-threading if available

            target_pts = 0
            if at is not None and at > 0:
                # Seek to the keyframe before the timestamp
                # time_base is usually 1/timescale
                target_pts = int(at / stream.time_base)
                container.seek(target_pts, stream=stream)

            for frame in container.decode(stream):
                if time.monotonic() >= deadline:
                    raise ExternalToolTimeoutError(
                        f"PyAV frame extraction timed out after "
                        f"{_PYAV_FRAME_TIMEOUT_SECONDS:g} seconds"
                    )
                # We seeked to the nearest keyframe, so we may need to decode
                # forward to reach the exact target time.
                if frame.pts is None or frame.pts < target_pts:
                    continue

                # Once we reach or pass the target, use this frame
                image = frame.to_image()
                image = _orient_pil_frame_from_metadata(source, image)

                # Handle scaling if requested
                if (
                    scale is not None
                    and scale[0] > 0
                    and scale[1] > 0
                ):
                    max_width, max_height = scale
                    # Calculate new size preserving aspect ratio, ensuring it fits in box
                    # This logic mirrors the ffmpeg 'force_original_aspect_ratio=decrease'
                    w, h = image.size
                    ratio = min(max_width / w, max_height / h)

                    if ratio < 1.0:
                        # Calculate new size preserving aspect ratio, ensuring it fits in box
                        # Use max(2, trunc(x/2)*2) to match ffmpeg's behavior and ensure even dimensions
                        new_width = max(2, int((w * ratio) / 2) * 2)
                        new_height = max(2, int((h * ratio) / 2) * 2)

                        image = image.resize((new_width, new_height), resample=3) # LANCZOS = 3 (usually)

                return image

            if time.monotonic() >= deadline:
                raise ExternalToolTimeoutError(
                    f"PyAV frame extraction timed out after "
                    f"{_PYAV_FRAME_TIMEOUT_SECONDS:g} seconds"
                )
            return None

    except ExternalToolTimeoutError:
        raise
    except TimeoutError as exc:
        raise ExternalToolTimeoutError(
            f"PyAV frame extraction timed out after "
            f"{_PYAV_FRAME_TIMEOUT_SECONDS:g} seconds"
        ) from exc
    except Exception:
        # Fallback to other methods if PyAV fails for any reason
        return None


def _orient_pil_frame_from_metadata(source: Path, image: "Image.Image") -> "Image.Image":
    """Rotate a decoded PIL frame to match ffmpeg's display orientation."""
    cw_degrees, _, _, _ = probe_video_rotation_info(source)
    if cw_degrees not in {90, 180, 270}:
        return image
    return image.rotate(-cw_degrees, expand=True)


def extract_video_frame(
    source: Path,
    *,
    at: Optional[float] = None,
    scale: Optional[tuple[int, int]] = None,
    format: str = "jpeg",
) -> bytes:
    """Return a still frame extracted from *source*.

    Parameters
    ----------
    source:
        Path to the input video file.
    at:
        Timestamp in seconds to sample. When ``None`` the first frame is used.
    scale:
        Optional ``(width, height)`` hint used to scale the output frame while
        preserving aspect ratio.
    format:
        Output image format. ``"jpeg"`` is used by default because Qt decoders
        handle it more reliably on Windows. ``"png"`` remains available for
        callers that prefer lossless output.
    """

    fmt = format.lower()
    if fmt not in {"png", "jpeg"}:
        raise ValueError("format must be either 'png' or 'jpeg'")

    with media_access.read(source):
        try:
            return _extract_with_ffmpeg(source, at=at, scale=scale, format=fmt)
        except ExternalToolTimeoutError:
            raise
        except ExternalToolError as exc:
            fallback = _extract_with_opencv(source, at=at, scale=scale, format=fmt)
            if fallback is not None:
                return fallback
            raise exc


def _extract_with_ffmpeg(
    source: Path,
    *,
    at: Optional[float],
    scale: Optional[tuple[int, int]],
    format: str,
) -> bytes:
    codec = "png" if format == "png" else "mjpeg"

    command: list[str] = [
        "ffmpeg",
        "-hwaccel",
        "auto",
        "-hide_banner",
        "-loglevel",
        _FFMPEG_LOG_LEVEL,
        "-nostdin",
        "-y",
    ]
    if at is not None:
        command += ["-ss", f"{max(at, 0):.3f}"]
    # Security: Ensure absolute path to prevent argument injection if filename starts with '-'
    command += [
        "-i",
        str(source.absolute()),
        "-an",
        "-frames:v",
        "1",
        "-vsync",
        "0",
    ]
    filters: list[str] = []
    if scale is not None:
        width, height = scale
        if width > 0 and height > 0:
            # Note: ffmpeg syntax for force_original_aspect_ratio requires specific handling
            # In complex filtergraphs, we just construct the scale filter carefully.
            # Using 'decrease' ensures the output fits within the bounding box.
            filters.append(
                "scale='min({w},iw)':'min({h},ih)':force_original_aspect_ratio=decrease".format(
                    w=width,
                    h=height,
                )
            )
    if format == "jpeg":
        if not filters:
            filters.append("scale=iw:ih")
        # Ensure dimensions are even for MJPEG
        filters.append("scale='max(2,trunc(iw/2)*2)':'max(2,trunc(ih/2)*2)'")
    if format == "png":
        filters.append("format=rgba")
    else:
        filters.append("format=yuv420p")
    if filters:
        command += ["-vf", ",".join(filters)]
    command += ["-f", "image2", "-vcodec", codec]
    if format == "jpeg":
        command += ["-q:v", "2"]

    command.append("pipe:1")
    process = _run_command(
        command,
        timeout_seconds=_FFMPEG_FRAME_COMMAND_TIMEOUT_SECONDS,
    )

    if process.returncode != 0 or not process.stdout:
        stderr = process.stderr.decode("utf-8", "ignore").strip()
        raise ExternalToolError(
            f"ffmpeg failed to extract frame from {source}: {stderr or 'unknown error'}"
        )
    return process.stdout


def _extract_with_opencv(
    source: Path,
    *,
    at: Optional[float],
    scale: Optional[tuple[int, int]],
    format: str,
) -> Optional[bytes]:
    cv2_module = _load_cv2()
    if cv2_module is None:
        return None

    try:
        # Security: Ensure absolute path to prevent argument injection if filename starts with '-'
        capture = cv2_module.VideoCapture(str(source.absolute()))
    except Exception:
        return None

    is_opened = True
    try:
        is_opened = bool(capture.isOpened())
    except Exception:
        is_opened = False
    if not is_opened:
        try:
            capture.release()
        except Exception:
            pass
        return None

    try:
        # FFmpeg-backed OpenCV can apply the display matrix during read(),
        # including half turns that cannot be detected from the frame shape.
        auto_rotation = getattr(cv2_module, "CAP_PROP_ORIENTATION_AUTO", None)
        orientation = getattr(cv2_module, "CAP_PROP_ORIENTATION_META", None)
        try:
            oriented = (
                auto_rotation is not None and orientation is not None
                and capture.get(auto_rotation) == 1
                and capture.get(orientation) % 360 in (90, 180, 270)
            )
        except Exception:  # Some capture backends reject optional properties.
            oriented = False
        if at is not None and at >= 0:
            seconds = max(at, 0.0)
            try:
                positioned = capture.set(
                    getattr(cv2_module, "CAP_PROP_POS_MSEC", 0),
                    seconds * 1000.0,
                )
            except Exception:
                positioned = False
            if not positioned:
                try:
                    fps = capture.get(getattr(cv2_module, "CAP_PROP_FPS", 5.0))
                except Exception:
                    fps = 0.0
                if fps and fps > 0:
                    try:
                        capture.set(
                            getattr(cv2_module, "CAP_PROP_POS_FRAMES", 1),
                            max(int(round(fps * seconds)), 0),
                        )
                    except Exception:
                        pass
        ok, frame = capture.read()
    except Exception:
        return None
    finally:
        try:
            capture.release()
        except Exception:
            pass

    if not ok or frame is None:
        return None

    target_frame = frame if oriented else _orient_opencv_frame_from_metadata(source, frame)
    try:
        height, width = target_frame.shape[:2]
    except Exception:
        return None
    if (
        scale is not None
        and width > 0
        and height > 0
        and scale[0] > 0
        and scale[1] > 0
    ):
        max_width, max_height = scale
        ratio = min(max_width / width, max_height / height)
        if ratio < 1.0:
            new_width = max(int(width * ratio), 1)
            new_height = max(int(height * ratio), 1)
            if format == "jpeg":
                if new_width % 2 == 1 and new_width > 1:
                    new_width -= 1
                if new_height % 2 == 1 and new_height > 1:
                    new_height -= 1
            interpolation = getattr(cv2_module, "INTER_AREA", 3)
            try:
                target_frame = cv2_module.resize(
                    target_frame,
                    (new_width, new_height),
                    interpolation=interpolation,
                )
            except Exception:
                return None

    extension = ".png" if format == "png" else ".jpg"
    params: list[int] = []
    if format == "jpeg":
        jpeg_quality = getattr(cv2_module, "IMWRITE_JPEG_QUALITY", None)
        if jpeg_quality is not None:
            params = [int(jpeg_quality), 92]

    try:
        success, buffer = cv2_module.imencode(extension, target_frame, params)
    except Exception:
        return None

    if not success:
        return None

    try:
        return bytes(buffer)
    except Exception:
        return None


def _orient_opencv_frame_from_metadata(source: Path, frame: Any) -> Any:
    """Rotate an OpenCV frame to match ffmpeg's display orientation."""
    cv2_module = _load_cv2()
    if cv2_module is None:
        return frame

    cw_degrees, _, _, _ = probe_video_rotation_info(source)
    if cw_degrees == 90:
        rotate_flag = getattr(cv2_module, "ROTATE_90_CLOCKWISE", None)
    elif cw_degrees == 180:
        rotate_flag = getattr(cv2_module, "ROTATE_180", None)
    elif cw_degrees == 270:
        rotate_flag = getattr(cv2_module, "ROTATE_90_COUNTERCLOCKWISE", None)
    else:
        rotate_flag = None

    if rotate_flag is None:
        return frame
    try:
        return cv2_module.rotate(frame, rotate_flag)
    except Exception:
        return frame


def _probe_video_rotation_cache_key(source: Path) -> _VideoProbeKey | None:
    """Return a cache key that invalidates when the file metadata changes."""

    try:
        resolved = source.resolve()
    except OSError:
        resolved = source

    try:
        stat = resolved.stat()
    except OSError:
        return None

    return _video_probe_key(resolved, FileRevision.from_stat(stat))


def _video_probe_key(path: Path, revision: FileRevision) -> _VideoProbeKey:
    return (str(path), revision.mtime_ns, revision.size_bytes, revision.ctime_ns, revision.device, revision.inode)


def remember_indexed_video_facts(source: Path, revision: FileRevision, ffprobe_result: dict) -> None:
    """Publish facts from a scan's existing probe, only for the version it inspected."""
    try:
        path = source.resolve(strict=True)
        if not revision.inode or FileRevision.from_stat(path.stat()) != revision:
            return
        facts = video_metadata_from_probe(ffprobe_result)
    except (OSError, ValueError, TypeError, OverflowError):
        return
    if facts.natural_zero_start and facts.pixel_format in {"yuv420p", "nv12"}:
        try:
            if video_metadata_from_preview_header(ffprobe_result) is not None:
                facts = replace(facts, limited_probe_metadata=True)
        except (ValueError, TypeError, OverflowError):
            pass
    key = _video_probe_key(path, revision)
    if _validated_tracks(ffprobe_result) is not None:
        facts = replace(facts, self_describing_tracks=True)
    with _PROBE_LOCK:
        _INDEXED_VIDEO_FACTS[key] = facts
        _INDEXED_VIDEO_FACTS.move_to_end(key)
        if len(_INDEXED_VIDEO_FACTS) > 512:
            _INDEXED_VIDEO_FACTS.popitem(last=False)


def indexed_video_facts(path: Path, revision: FileRevision) -> VideoMetadata | None:
    key = _video_probe_key(path, revision)
    with _PROBE_LOCK:
        facts = _INDEXED_VIDEO_FACTS.get(key)
        if facts is not None:
            _INDEXED_VIDEO_FACTS.move_to_end(key)
        return facts


def clear_indexed_video_facts() -> None:
    """Reset the process-local facts for a benchmarked metadata miss."""
    with _PROBE_LOCK:
        _INDEXED_VIDEO_FACTS.clear()


@contextmanager
def _video_probe_lease(key: _VideoProbeKey, cancelled=None):
    # lru_cache is thread-safe, but concurrent misses still execute twice.
    # Keep one lock per live key, retiring it after the last subscriber.
    with _PROBE_LOCK:
        lock, users = _PROBE_INFLIGHT.get(key, (Lock(), 0))
        _PROBE_INFLIGHT[key] = (lock, users + 1)
    acquired = False
    try:
        while not acquired:
            if cancelled is not None and cancelled():
                raise InterruptedError("Media probe subscriber cancelled")
            acquired = lock.acquire(timeout=.05)
        if cancelled is not None and cancelled():
            raise InterruptedError("Media probe subscriber cancelled")
        yield
    finally:
        if acquired:
            lock.release()
        with _PROBE_LOCK:
            _, users = _PROBE_INFLIGHT[key]
            if users == 1:
                _PROBE_INFLIGHT.pop(key)
            else:
                _PROBE_INFLIGHT[key] = (lock, users - 1)


def _pyav_display_matrix_rotation(frame) -> float | None:
    for data in frame.side_data:
        if data.type.name != "DISPLAYMATRIX":
            continue
        if hasattr(frame, "rotation"):
            return frame.rotation
        # Older PyAV versions expose the libav display matrix as a buffer.
        a, b, _, c, d, _, _, _, _ = struct.unpack_from("=9i", data)
        scale_x, scale_y = math.hypot(a, c), math.hypot(b, d)
        if scale_x == 0 or scale_y == 0:
            raise ValueError("Invalid PyAV video display matrix")
        return -math.degrees(math.atan2(b / scale_y, a / scale_x))
    return None


def _probe_video_metadata_pyav(source: Path) -> VideoMetadata:
    av_module = _load_av()
    if av_module is None:
        raise ExternalToolError("PyAV is unavailable")

    cancelled = getattr(_PROBE_CONTEXT, "cancelled", None)
    if cancelled is not None and cancelled():
        raise InterruptedError("Media probe subscriber cancelled")
    timeout = _FFPROBE_COMMAND_TIMEOUT_SECONDS
    deadline = time.monotonic() + timeout
    try:
        with media_access.read(source), av_module.open(str(source), timeout=(timeout, timeout)) as container:
            stream = select_pyav_video_stream(container.streams.video)
            if stream is None:
                raise ValueError("No playable PyAV video stream")

            # PyAV exposes the display matrix on decoded frames. Take one
            # frame, with the same cancellation and timeout budget as ffprobe.
            frame = None
            for packet in container.demux(stream):
                if cancelled is not None and cancelled():
                    raise InterruptedError("Media probe subscriber cancelled")
                if time.monotonic() >= deadline:
                    raise ExternalToolTimeoutError("PyAV video metadata probe timed out")
                frame = next(iter(packet.decode()), None)
                if frame is not None:
                    break
            if time.monotonic() >= deadline:
                raise ExternalToolTimeoutError("PyAV video metadata probe timed out")
            if frame is None:
                raise ValueError("No decoded PyAV video frame")

            duration = container.duration / av_module.time_base if container.duration else None
            if not duration and stream.duration and stream.time_base:
                duration = float(stream.duration * stream.time_base)
            rotation = _pyav_display_matrix_rotation(frame)
            transfer = getattr(stream.codec_context, "color_trc", None)
            return video_metadata_from_probe({
                "format": {"duration": duration, "tags": container.metadata},
                "streams": [{
                    "codec_type": "video",
                    "width": frame.width,
                    "height": frame.height,
                    "tags": stream.metadata,
                    "color_transfer": _AV_COLOR_TRANSFERS.get(transfer, "unknown"),
                    "side_data_list": (
                        [{"side_data_type": "Display Matrix", "rotation": rotation}]
                        if rotation is not None else []
                    ),
                }],
            })
    except av_module.FFmpegError as exc:
        raise ExternalToolError("PyAV could not inspect video metadata") from exc


def _probe_video_metadata_uncached(source: Path) -> VideoMetadata:
    try:
        return video_metadata_from_probe(probe_media(source))
    except (ExternalToolError, ValueError, TypeError) as probe_error:
        try:
            return _probe_video_metadata_pyav(source)
        except InterruptedError:
            raise
        except (ExternalToolError, OSError, ValueError, TypeError, struct.error) as fallback_error:
            raise probe_error from fallback_error


@lru_cache(maxsize=512)
def _probe_video_rotation_info_cached(
    resolved_path: str, mtime_ns: int, size: int, ctime_ns: int = 0, device: int = 0, inode: int = 0,
) -> VideoMetadata:
    del mtime_ns, size, ctime_ns, device, inode
    # Failures are exceptions and therefore are never retained by lru_cache.
    return _probe_video_metadata_uncached(Path(resolved_path))


def probe_video_metadata(
    source: Path, *, cancelled: Callable[[], bool] | None = None, revision: FileRevision | None = None,
) -> VideoMetadata:
    """Probe versioned container facts once, including concurrent Detail/preview requests.

    This API performs stat/probe I/O and belongs exclusively on worker threads.
    Unknown metadata raises rather than becoming a successful zero-rotation entry.
    """
    key, result = _probe_versioned_video(
        source, _probe_video_metadata_uncached, _probe_video_rotation_info_cached, cancelled,
        key=_video_probe_key(source, revision) if revision is not None else None,
    )
    if key is not None:
        with _PROBE_LOCK:
            _LINUX_180_HINT_CACHE[key[0]] = (key, result.linux_180_hint)
            while len(_LINUX_180_HINT_CACHE) > 512:
                _LINUX_180_HINT_CACHE.pop(next(iter(_LINUX_180_HINT_CACHE)))
    return result


def _probe_video_header(source: Path) -> VideoMetadata | None:
    try:
        return video_metadata_from_preview_header(probe_media(source, find_stream_info=False))
    except (ValueError, TypeError, OverflowError):
        return None


def _validated_tracks(meta: dict) -> VideoMetadata | None:
    try:
        return fast_video_header(meta)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError):
        return None


@lru_cache(maxsize=512)
def _probe_video_header_cached(
    resolved_path: str, mtime_ns: int, size: int, ctime_ns: int, device: int, inode: int,
    *, late_audio: bool = False,
) -> VideoMetadata | None:
    path = Path(resolved_path)
    if not late_audio:
        return _probe_video_header(path)
    with media_access.read(path), path.open("rb") as source:
        duration = late_audio_duration(source, size)
    if duration is None:
        return None
    revision = FileRevision(size, mtime_ns, ctime_ns, device, inode)
    facts = indexed_video_facts(path, revision)
    if facts is None:
        facts = _validated_tracks(probe_media(path, find_stream_info=False))
    if (facts is None or not facts.self_describing_tracks or not facts.duration_sec
            or abs(facts.duration_sec - duration) > 0.001):
        return None
    return facts


def probe_late_audio_header(
    path: Path, revision: FileRevision, *, cancelled: Callable[[], bool] | None = None,
) -> VideoMetadata | None:
    """Share the header cache and cancellation lease with both presentation paths."""
    try:
        _, facts = _probe_versioned_video(
            path, _probe_video_header, partial(_probe_video_header_cached, late_audio=True),
            cancelled, key=_video_probe_key(path, revision),
        )
        return facts
    except InterruptedError:
        raise
    except (OSError, ExternalToolError):
        return None


def probe_video_preview_header(
    source: Path, *, cancelled: Callable[[], bool] | None = None,
) -> VideoMetadata | None:
    """Keep header facts and unsupported headers separate from full probe results."""
    _, facts = _probe_versioned_video(
        source, _probe_video_header, _probe_video_header_cached, cancelled,
    )
    return facts


def _probe_versioned_video[T](
    source: Path,
    uncached: Callable[[Path], T],
    cached: Callable[..., T],
    cancelled: Callable[[], bool] | None,
    *, key: _VideoProbeKey | None = None,
) -> tuple[_VideoProbeKey | None, T]:
    if key is None:
        key = _probe_video_rotation_cache_key(source)
    previous_cancelled = getattr(_PROBE_CONTEXT, "cancelled", None)
    try:
        if key is None:
            _PROBE_CONTEXT.cancelled = cancelled
            result = uncached(source)
            if cancelled is not None and cancelled():
                raise InterruptedError("Media probe subscriber cancelled")
            return key, result
        # Thumbnail extraction may already own a read. Take the reentrant
        # media lock first so a queued GPS writer cannot cause lock inversion.
        with media_access.read(Path(key[0])), _video_probe_lease(key, cancelled):
            def owner_cancelled():
                if cancelled is None or not cancelled():
                    return False
                # A cancelled owner must not kill work still required by a
                # live Detail/preview subscriber for the same source version.
                with _PROBE_LOCK:
                    return _PROBE_INFLIGHT[key][1] == 1
            _PROBE_CONTEXT.cancelled = owner_cancelled if cancelled is not None else None
            result = cached(*key)
            if cancelled is not None and cancelled():
                raise InterruptedError("Media probe subscriber cancelled")
            return key, result
    finally:
        _PROBE_CONTEXT.cancelled = previous_cancelled


def probe_video_rotation_info(source: Path) -> tuple[int, int, int, bool]:
    """Compatibility API; new preparation callers retain explicit probe failure."""
    try:
        result = probe_video_metadata(source)
        return result.rotation_cw, result.raw_width, result.raw_height, result.linux_180_hint
    except (ExternalToolError, ValueError, TypeError, OverflowError):
        return (0, 0, 0, False)


def _probe_video_rotation_info_uncached(source: Path) -> tuple[int, int, int, bool]:
    try:
        result = _probe_video_metadata_uncached(source)
        return result.rotation_cw, result.raw_width, result.raw_height, result.linux_180_hint
    except (ExternalToolError, ValueError, TypeError, OverflowError):
        return (0, 0, 0, False)


def probe_video_rotation(source: Path) -> tuple[int, int, int]:
    cw, raw_w, raw_h, _ = probe_video_rotation_info(source)
    return (cw, raw_w, raw_h)


def get_linux_180_prerotate_hint(source: Path) -> bool:
    """Worker-only compatibility lookup, invalidated by source file replacement."""
    key = _probe_video_rotation_cache_key(source)
    if key is None:
        return False
    with _PROBE_LOCK:
        entry = _LINUX_180_HINT_CACHE.get(key[0])
    return bool(entry and entry[0] == key and entry[1])


def probe_media(source: Path, *, find_stream_info: bool = True) -> Dict[str, Any]:
    """Return ffprobe metadata for *source*.

    The JSON structure mirrors ffprobe's ``show_format`` and ``show_streams``
    output. ``ExternalToolError`` is raised when the toolchain is unavailable or
    returns an error.
    """

    command = [
        "ffprobe",
        "-hide_banner",
        "-loglevel",
        _FFMPEG_LOG_LEVEL,
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
    ]
    if not find_stream_info:
        command.append("-nofind_stream_info")
    command.append(str(source.absolute()))

    with media_access.read(source):
        cancellation = getattr(_PROBE_CONTEXT, "cancelled", None)
        options = {"cancelled": cancellation} if cancellation is not None else {}
        process = _run_command(
            command, timeout_seconds=_FFPROBE_COMMAND_TIMEOUT_SECONDS, **options,
        )
    if process.returncode != 0 or not process.stdout:
        stderr = process.stderr.decode("utf-8", "ignore").strip()
        raise ExternalToolError(
            f"ffprobe failed to inspect {source}: {stderr or 'unknown error'}"
        )
    try:
        return json.loads(process.stdout.decode("utf-8"))
    except json.JSONDecodeError as exc:
        raise ExternalToolError("ffprobe returned invalid JSON output") from exc
