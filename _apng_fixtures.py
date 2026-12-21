"""Builders of animated PNG files, chunk by chunk, for the image tests."""

from __future__ import annotations

import struct
import zlib

import _image_fixtures as fx

MAX_PIXELS = 50_000_000
EXIF = b"Exif\x00\x00" + fx.build_exif(orientation=1)
WIDTH, HEIGHT = 8, 6


def chunk(kind: bytes, payload: bytes) -> bytes:
    crc = struct.pack(">I", zlib.crc32(kind + payload))
    return struct.pack(">I", len(payload)) + kind + payload + crc


def pixels(colour: tuple[int, ...], width: int = WIDTH, height: int = HEIGHT) -> bytes:
    return zlib.compress((b"\x00" + bytes(colour) * width) * height)


def control(sequence: int, width: int = WIDTH, height: int = HEIGHT, ops: int = 0) -> bytes:
    """An ``fcTL`` at the corner, 100 ms; ``ops`` is disposal << 8 | blend."""
    fields = struct.pack(">IIIIIHHH", sequence, width, height, 0, 0, 10, 100, ops)
    return chunk(b"fcTL", fields)


def frame(sequence: int, data: bytes) -> bytes:
    return chunk(b"fdAT", struct.pack(">I", sequence) + data)


def count(frames: int) -> bytes:
    return chunk(b"acTL", struct.pack(">II", frames, 0))


def png(*chunks: bytes, orientation: int = 1, colour_type: int = 6) -> bytes:
    header = struct.pack(">IIBBBBB", WIDTH, HEIGHT, 8, colour_type, 0, 0, 0)
    exif = chunk(b"eXIf", fx.build_exif(orientation=orientation)) if orientation != 1 else b""
    body = chunk(b"IHDR", header) + exif + b"".join(chunks) + chunk(b"IEND", b"")
    return b"\x89PNG\r\n\x1a\n" + body


RED, BLUE, GREEN, CLEAR = (255, 0, 0, 255), (0, 0, 255, 255), (0, 255, 0, 255), (0, 0, 0, 0)
STILL = chunk(b"IDAT", pixels(RED))
