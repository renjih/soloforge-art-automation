"""Shared synthetic asset builders and isolated CLI runner for unittest."""

from __future__ import annotations

import json
import math
import os
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

from PIL import Image, PngImagePlugin

RELEASE_ROOT = Path(__file__).resolve().parent.parent


def clean_subprocess_env() -> dict[str, str]:
    """Build a minimal portable subprocess environment without inheriting secrets or tokens."""
    env: dict[str, str] = {
        "PATH": os.environ.get("PATH") or os.defpath,
        "PYTHONPATH": str(RELEASE_ROOT),
        "PYTHONIOENCODING": "utf-8",
        "PYTHONDONTWRITEBYTECODE": "1",
        "LC_ALL": "C.UTF-8",
        "LANG": "C.UTF-8",
    }
    safe_keys = ("TMPDIR", "TEMP", "TMP") + (("SYSTEMROOT", "WINDIR") if os.name == "nt" else ())
    for safe_key in safe_keys:
        if safe_key in os.environ:
            env[safe_key] = os.environ[safe_key]
    return env


def run_cli(*args: str, cwd: Path | None = None) -> tuple[subprocess.CompletedProcess[str], dict[str, Any] | None]:
    """Invoke `python -m sfart <args>` with an isolated environment."""
    proc = subprocess.run(
        [sys.executable, "-m", "sfart", *args],
        cwd=str(cwd or RELEASE_ROOT),
        env=clean_subprocess_env(),
        capture_output=True,
        text=True,
        check=False,
    )
    parsed: dict[str, Any] | None = None
    stripped = proc.stdout.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            parsed = None
    return proc, parsed


def make_rgba_png(
    path: Path,
    *,
    size: tuple[int, int] = (32, 32),
    fill: tuple[int, int, int, int] = (30, 40, 60, 255),
    patches: list[tuple[tuple[int, int, int, int], tuple[int, int, int, int]]] | None = None,
    metadata: dict[str, str] | None = None,
) -> Path:
    """Write a tiny synthetic RGBA PNG with optional colored rectangles and PNG text chunks."""
    img = Image.new("RGBA", size, fill)
    if patches:
        for (x0, y0, x1, y1), color in patches:
            block = Image.new("RGBA", (x1 - x0, y1 - y0), color)
            img.paste(block, (x0, y0))
    pnginfo = None
    if metadata:
        pnginfo = PngImagePlugin.PngInfo()
        for key, value in metadata.items():
            pnginfo.add_text(key, value)
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="PNG", pnginfo=pnginfo)
    return path


def make_apng(path: Path, *, size: tuple[int, int] = (32, 32)) -> Path:
    """Write a tiny 2-frame Animated PNG (APNG) for static-PNG rejection tests."""
    f1 = Image.new("RGBA", size, (220, 40, 40, 255))
    f2 = Image.new("RGBA", size, (40, 220, 40, 255))
    path.parent.mkdir(parents=True, exist_ok=True)
    f1.save(path, format="PNG", save_all=True, append_images=[f2], duration=100, loop=0)
    return path


def make_animated_gif(path: Path, *, size: tuple[int, int] = (32, 32)) -> Path:
    """Write a tiny 2-frame animated GIF for static-PNG rejection tests."""
    f1 = Image.new("RGBA", size, (220, 40, 40, 255))
    f2 = Image.new("RGBA", size, (40, 40, 220, 255))
    path.parent.mkdir(parents=True, exist_ok=True)
    f1.save(path, format="GIF", save_all=True, append_images=[f2], duration=100, loop=0)
    return path


def make_jpeg(path: Path, *, size: tuple[int, int] = (32, 32)) -> Path:
    """Write a tiny JPEG for static-PNG rejection tests."""
    img = Image.new("RGB", size, (80, 120, 160))
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path, format="JPEG")
    return path


def make_16bit_png(
    path: Path,
    *,
    color_type: int = 2,
    size: tuple[int, int] = (8, 8),
    sample_values: tuple[int, ...] | None = None,
) -> Path:
    """Write a valid raw 16-bit PNG with IHDR bit_depth=16 (grayscale=0, RGB=2, GA=4, RGBA=6)."""
    channels_by_type = {0: 1, 2: 3, 4: 2, 6: 4}
    if color_type not in channels_by_type:
        raise ValueError(f"Unsupported 16-bit PNG color_type={color_type}")
    channels = channels_by_type[color_type]
    width, height = size
    vals = sample_values or tuple(0x8001 + i for i in range(channels))
    if len(vals) != channels:
        raise ValueError("sample_values length must match channel count")

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + ctype
            + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
        )

    pixel = b"".join(struct.pack(">H", v & 0xFFFF) for v in vals)
    scanline = b"\x00" + (pixel * width)
    raw_idat = zlib.compress(scanline * height)
    ihdr = struct.pack(">IIBBBBB", width, height, 16, color_type, 0, 0, 0)
    png_bytes = (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", raw_idat)
        + _chunk(b"IEND", b"")
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(png_bytes)
    return path


def make_png_decompression_bomb_bytes(width: int = 20000, height: int = 20000) -> bytes:
    """Build a tiny (~68 byte) PNG header declaring huge dimensions to trigger decompression bomb checks."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + ctype
            + data
            + struct.pack(">I", zlib.crc32(ctype + data) & 0xFFFFFFFF)
        )

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(b"\x00" * 16)
    return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", idat) + _chunk(b"IEND", b"")


def read_png_chunk_types(path: Path) -> list[bytes]:
    """Parse raw PNG chunk type identifiers (e.g., b'IHDR', b'tEXt', b'IDAT', b'IEND')."""
    raw = path.read_bytes()
    if raw[:8] != b"\x89PNG\r\n\x1a\n":
        raise AssertionError("Not a PNG file")
    offset = 8
    chunk_types: list[bytes] = []
    while offset + 8 <= len(raw):
        length = struct.unpack_from(">I", raw, offset)[0]
        ctype = raw[offset + 4 : offset + 8]
        chunk_types.append(ctype)
        offset += 12 + length
    return chunk_types


def flip_png_chunk_crc_bit(raw_png: bytes, chunk_type: bytes = b"IDAT") -> bytes:
    """Flip the least-significant bit of the CRC32 for the first matching PNG chunk."""
    if len(raw_png) < 8 or raw_png[:8] != b"\x89PNG\r\n\x1a\n":
        raise AssertionError("Not a PNG payload")
    out = bytearray(raw_png)
    offset = 8
    while offset + 12 <= len(out):
        length = struct.unpack_from(">I", out, offset)[0]
        ctype = bytes(out[offset + 4 : offset + 8])
        crc_end = offset + 12 + length
        if crc_end > len(out):
            raise AssertionError("Truncated PNG chunk")
        if ctype == chunk_type:
            out[crc_end - 1] ^= 0x01
            return bytes(out)
        offset = crc_end
    raise AssertionError(f"Chunk {chunk_type!r} not found in PNG")


def build_glb_bytes(gltf_obj: dict[str, Any], bin_bytes: bytes | None = None) -> bytes:
    """Pack a glTF 2.0 JSON dict and optional BIN payload into a spec-compliant GLB."""
    json_raw = json.dumps(gltf_obj, separators=(",", ":")).encode("utf-8")
    json_pad = (4 - (len(json_raw) % 4)) % 4
    json_chunk_body = json_raw + (b" " * json_pad)

    chunks = bytearray()
    chunks += struct.pack("<II", len(json_chunk_body), 0x4E4F534A)
    chunks += json_chunk_body

    if bin_bytes is not None:
        bin_pad = (4 - (len(bin_bytes) % 4)) % 4
        bin_chunk_body = bin_bytes + (b"\x00" * bin_pad)
        chunks += struct.pack("<II", len(bin_chunk_body), 0x004E4942)
        chunks += bin_chunk_body

    total_length = 12 + len(chunks)
    header = struct.pack("<4sII", b"glTF", 2, total_length)
    return header + bytes(chunks)


def build_minimal_valid_glb(
    path: Path,
    *,
    vertices: list[tuple[float, float, float]] | None = None,
    indices: list[int] | None = None,
    embed_png_bytes: bytes | None = None,
    include_material_texture: bool = False,
) -> Path:
    """Write a tiny valid self-contained GLB 2.0 triangle mesh with valid POSITION min/max."""
    verts = vertices or [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)]
    idxs = indices or [0, 1, 2]

    pos_bytes = b"".join(struct.pack("<3f", *v) for v in verts)
    idx_bytes = b"".join(struct.pack("<H", i) for i in idxs)
    # Pad idx_bytes to 4-byte boundary for clean layout.
    idx_pad = (4 - (len(idx_bytes) % 4)) % 4
    bin_payload = pos_bytes + idx_bytes + (b"\x00" * idx_pad)

    finite_verts = [v for v in verts if all(math.isfinite(c) for c in v)]
    if finite_verts:
        pos_min = [min(v[i] for v in finite_verts) for i in range(3)]
        pos_max = [max(v[i] for v in finite_verts) for i in range(3)]
    else:
        pos_min = [0.0, 0.0, 0.0]
        pos_max = [0.0, 0.0, 0.0]

    buffer_views: list[dict[str, Any]] = [
        {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bytes)},
        {"buffer": 0, "byteOffset": len(pos_bytes), "byteLength": len(idx_bytes)},
    ]
    images: list[dict[str, Any]] = []
    if embed_png_bytes is not None:
        img_offset = len(bin_payload)
        bin_payload += embed_png_bytes
        buffer_views.append(
            {"buffer": 0, "byteOffset": img_offset, "byteLength": len(embed_png_bytes)}
        )
        images.append({"bufferView": 2, "mimeType": "image/png"})

    primitive: dict[str, Any] = {
        "attributes": {"POSITION": 0},
        "indices": 1,
        "mode": 4,
    }
    gltf: dict[str, Any] = {
        "asset": {"version": "2.0", "generator": "sfart-test"},
        "scene": 0,
        "scenes": [{"nodes": [0]}],
        "nodes": [{"mesh": 0, "name": "TestTriangle"}],
        "meshes": [
            {
                "name": "TriangleMesh",
                "primitives": [primitive],
            }
        ],
        "buffers": [{"byteLength": len(bin_payload)}],
        "bufferViews": buffer_views,
        "accessors": [
            {
                "bufferView": 0,
                "componentType": 5126,
                "count": len(verts),
                "type": "VEC3",
                "min": pos_min,
                "max": pos_max,
            },
            {
                "bufferView": 1,
                "componentType": 5123,
                "count": len(idxs),
                "type": "SCALAR",
            },
        ],
    }
    if images:
        gltf["images"] = images
        if include_material_texture:
            gltf["samplers"] = [{"magFilter": 9729, "minFilter": 9987, "wrapS": 10497, "wrapT": 10497}]
            gltf["textures"] = [{"sampler": 0, "source": 0}]
            gltf["materials"] = [
                {
                    "name": "LanternMat",
                    "pbrMetallicRoughness": {"baseColorTexture": {"index": 0}},
                }
            ]
            primitive["material"] = 0

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(build_glb_bytes(gltf, bin_payload))
    return path
