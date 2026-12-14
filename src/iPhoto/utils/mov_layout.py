"""Small, bounded ISO BMFF index inspection for local, seekable videos."""

from __future__ import annotations

import struct
from typing import BinaryIO, NamedTuple

from ..domain.video_metadata import FAST_VIDEO_PROBE_BYTES


class _Box(NamedTuple):
    kind: bytes
    start: int  # payload, excluding the box header
    end: int


class _Index:
    """Only descend along known paths. Never materialize mdat or sample tables."""

    def __init__(self, source: BinaryIO) -> None:
        self.source = source
        self.remaining = 256

    def read(self, box: _Box, offset: int, size: int) -> bytes:
        if box.start + offset + size > box.end:
            raise ValueError("truncated box")
        self.source.seek(box.start + offset)
        data = self.source.read(size)
        if len(data) != size:
            raise ValueError("truncated input")
        return data

    def number(self, box: _Box, offset: int, size: int = 4) -> int:
        return int.from_bytes(self.read(box, offset, size), "big")

    def children(self, parent: _Box) -> list[_Box]:
        boxes = []
        offset = 0
        while parent.start + offset < parent.end:
            if not self.remaining:
                raise ValueError("index too complex")
            self.remaining -= 1
            size, kind = struct.unpack(">I4s", self.read(parent, offset, 8))
            header = 8
            if size == 1:
                size = self.number(parent, offset + 8, 8)
                header = 16
            end = parent.start + offset + size
            if size < header or end > parent.end:
                raise ValueError("invalid box length")
            boxes.append(_Box(kind, parent.start + offset + header, end))
            offset += size
        return boxes

    def first_chunk(self, tables: list[_Box], data: _Box) -> int:
        table = _one(tables, b"stco", b"co64")
        width = 8 if table.kind == b"co64" else 4
        count = self.number(table, 4)
        if not count or table.start + 8 + count * width > table.end:
            raise ValueError("invalid chunk table")
        offset = self.number(table, 8, width)
        if not data.start <= offset < data.end:
            raise ValueError("external or invalid chunk")
        return offset


def _one(boxes: list[_Box], *kinds: bytes) -> _Box:
    match, = (box for box in boxes if box.kind in kinds)
    return match


def late_audio_duration(source: BinaryIO, size: int) -> float | None:
    """Return movie duration only when the first audio chunk follows multiple samples."""
    index = _Index(source)
    try:
        top = index.children(_Box(b"", 0, size))
        data = _one(top, b"mdat")
        movie = index.children(_one(top, b"moov"))
        if any(box.kind in {b"moof", b"mvex", b"pssh"} for box in top + movie):
            return None
        tracks = {}
        first_size = 0
        for track in (box for box in movie if box.kind == b"trak"):
            media = index.children(_one(index.children(track), b"mdia"))
            kind = index.read(_one(media, b"hdlr"), 8, 4)
            if kind == b"tmcd":
                continue
            if kind not in {b"vide", b"soun"} or kind in tracks:
                return None
            info = index.children(_one(media, b"minf"))
            tables = index.children(_one(info, b"stbl"))
            description = _one(tables, b"stsd")
            if index.number(description, 4) != 1:
                return None
            tag = index.read(description, 12, 4)
            if kind == b"vide":
                if tag not in {b"avc1", b"hvc1"}:
                    return None
                sizes = _one(tables, b"stsz")
                count = index.number(sizes, 8)
                fixed = index.number(sizes, 4)
                if count < 2 or (not fixed and sizes.start + 12 + count * 4 > sizes.end):
                    return None
                first_size = fixed or index.number(sizes, 12)
            elif tag not in {b"mp4a", b"lpcm", b"sowt", b"twos", b"in24", b"in32"}:
                return None
            tracks[kind] = index.first_chunk(tables, data)
        if set(tracks) != {b"vide", b"soun"}:
            return None
        gap = tracks[b"soun"] - tracks[b"vide"]
        if not first_size or gap <= max(FAST_VIDEO_PROBE_BYTES, first_size):
            return None
        header = _one(movie, b"mvhd")
        version = index.number(header, 0, 1)
        if version not in (0, 1):
            return None
        scale_offset = 20 if version else 12
        scale = index.number(header, scale_offset)
        duration = index.number(header, scale_offset + 4, 8 if version else 4)
        return duration / scale if duration and scale else None
    except (ValueError, OSError):
        return None
