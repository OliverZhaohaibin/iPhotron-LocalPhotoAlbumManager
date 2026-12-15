"""Version-checked FFmpeg metadata adapter; never called from a paint/input path."""

from __future__ import annotations

from collections.abc import Mapping, Callable
from pathlib import Path
import stat
import struct
import sys
from typing import Any

from ...domain.video_metadata import FileRevision, VideoMetadata
from ...errors import ExternalToolError
from ...utils.ffmpeg import indexed_video_facts, probe_late_audio_header, probe_video_metadata, probe_video_preview_header


_WINDOWS_RECALL_ON_OPEN = 0x00040000
_WINDOWS_RECALL_ON_DATA_ACCESS = 0x00400000
_WINDOWS_RECALL = stat.FILE_ATTRIBUTE_OFFLINE | _WINDOWS_RECALL_ON_OPEN | _WINDOWS_RECALL_ON_DATA_ACCESS
# macOS sys/stat.h, absent from Python's stat constants on some builds.
_MACOS_SF_DATALESS = 0x40000000


class FileVideoMetadataService:
    fast_open_metadata = staticmethod(probe_late_audio_header)

    @staticmethod
    def can_preload(path: Path) -> bool:
        if not path.is_absolute() or path.drive.startswith("\\\\"):
            return False
        if sys.platform != "win32":
            from PySide6.QtCore import QStorageInfo

            # Inspect the enclosing volume without opening the media. The
            # subsequent file identity check also rejects dataless macOS files.
            volume = QStorageInfo(str(path.parent))
            filesystem = bytes(volume.fileSystemType()).lower()
            # Unknown filesystems can still play on confirmation.
            return volume.isReady() and filesystem in {
                b"apfs", b"hfs", b"msdos", b"exfat", b"vfat", b"ntfs", b"ntfs3",
                b"ext2", b"ext3", b"ext4", b"xfs", b"btrfs", b"zfs", b"f2fs",
                b"bcachefs", b"tmpfs", b"overlay",
            }
        import ctypes
        from ctypes import wintypes

        # RECALL_ON_OPEN is only reported by directory enumeration. Query the
        # exact name before resolving/opening the file, including on OneDrive.
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.GetDriveTypeW.argtypes = [wintypes.LPCWSTR]
        if kernel.GetDriveTypeW(path.anchor) != 3:  # DRIVE_FIXED, excludes mapped network drives
            return False
        data = wintypes.WIN32_FIND_DATAW()
        kernel.FindFirstFileW.argtypes = [wintypes.LPCWSTR, ctypes.POINTER(wintypes.WIN32_FIND_DATAW)]
        kernel.FindFirstFileW.restype = wintypes.HANDLE
        kernel.FindClose.argtypes = [wintypes.HANDLE]
        handle = kernel.FindFirstFileW(str(path), ctypes.byref(data))
        if handle == wintypes.HANDLE(-1).value:
            return False
        kernel.FindClose(handle)
        return not data.dwFileAttributes & (_WINDOWS_RECALL | stat.FILE_ATTRIBUTE_DIRECTORY)

    @staticmethod
    def identify_source(path: Path) -> tuple[Path, FileRevision, bool]:
        resolved = path.expanduser().resolve(strict=True)
        info = resolved.stat()
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Video source is not a regular file")
        can_open = bool(info.st_ino) and not (
            resolved.drive.startswith("\\\\") or getattr(info, "st_file_attributes", 0) & _WINDOWS_RECALL
            or (sys.platform == "darwin" and getattr(info, "st_flags", 0) & _MACOS_SF_DATALESS)
        )
        return resolved, FileRevision.from_stat(info), can_open

    @staticmethod
    def prepare_resolved(
        path: Path,
        revision: FileRevision,
        hints: Mapping[str, Any],
        *, allow_qt_fallback: bool = False, cancelled: Callable[[], bool] | None = None,
    ) -> VideoMetadata:
        if cancelled is not None and cancelled():
            raise InterruptedError("Video preparation cancelled")
        # A legacy Gallery row can disqualify an indexed hint. Only the
        # scan's full file identity can qualify it.
        if (
            sys.platform == "win32"
            and hints.get("source_mtime_ns", revision.mtime_ns) == revision.mtime_ns
            and hints.get("bytes", revision.size_bytes) == revision.size_bytes
        ):
            facts = indexed_video_facts(path, revision)
            if (facts is not None and facts.codec and facts.pixel_format
                    and facts.duration_sec and facts.transfer != "unknown"):
                return facts
        try:
            return probe_video_metadata(path, revision=revision, cancelled=cancelled)
        except (ExternalToolError, ValueError, TypeError):
            if not allow_qt_fallback:
                raise
            return VideoMetadata(None, 0, 0)

    @staticmethod
    def supports_limited_preview_probe(path: Path, revision: FileRevision) -> bool:
        facts = indexed_video_facts(path, revision)
        if facts is None or not facts.limited_probe_metadata or path.suffix.lower() not in {".mov", ".mp4"}:
            return False
        try:
            with path.open("rb", buffering=0) as source:
                for _ in range(16):
                    offset = source.tell()
                    header = source.read(8)
                    if len(header) != 8:
                        break
                    size, kind = struct.unpack(">I4s", header)
                    if size < 8 or kind in {b"mdat", b"moof"}:
                        break
                    if kind == b"moov":
                        return offset + size <= 64 * 1024
                    if offset + size > 4096:
                        break
                    source.seek(offset + size)
        except OSError:
            pass
        return False

    def prepare(
        self,
        path: Path,
        hints: Mapping[str, Any],
        *,
        allow_qt_fallback: bool = False,
        cancelled: Callable[[], bool] | None = None,
    ) -> tuple[Path, int, int, VideoMetadata]:
        def probe(resolved: Path, revision: FileRevision) -> VideoMetadata:
            return self.prepare_resolved(
                resolved, revision, hints, allow_qt_fallback=allow_qt_fallback, cancelled=cancelled,
            )

        return self._prepare_versioned(path, probe)

    def prepare_preview_header(
        self, path: Path, *, cancelled: Callable[[], bool] | None = None,
    ) -> tuple[Path, int, int, VideoMetadata] | None:
        if path.suffix.lower() not in {".mov", ".mp4"}:
            return None

        def probe(resolved: Path, _revision: FileRevision) -> VideoMetadata | None:
            try:
                return probe_video_preview_header(resolved, cancelled=cancelled)
            except ExternalToolError:
                return None

        resolved, size, mtime_ns, facts = self._prepare_versioned(path, probe)
        if facts is None:
            return None
        return resolved, size, mtime_ns, facts

    @staticmethod
    def _prepare_versioned[T](
        path: Path, probe: Callable[[Path, FileRevision], T],
    ) -> tuple[Path, int, int, T]:
        path = path.expanduser().resolve()
        for _attempt in range(2):
            revision = FileRevision.from_stat(path.stat())
            # Index size/mtime alone cannot prove that a same-size, copy2-style
            # replacement retained the indexed orientation. Probe once per full
            # file identity; the shared cache handles subsequent presses.
            facts = probe(path, revision)
            if revision == FileRevision.from_stat(path.stat()):
                return path, revision.size_bytes, revision.mtime_ns, facts
        raise OSError("Video changed during metadata preparation")
