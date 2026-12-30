"""Pillow image verification, metadata stripping, RGBA protected-region diff, and restoration."""

from __future__ import annotations

import dataclasses
import io
import os
import struct
import zlib
from pathlib import Path
from typing import Any, Sequence

from PIL import Image, ImageChops, UnidentifiedImageError

from sfart.db import sha256_bytes
from sfart.errors import IntegrityError, ValidationError

_PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
_PNG_ANIMATION_CHUNKS = frozenset({b"acTL", b"fcTL", b"fdAT"})
_SUPPORTED_PNG_BIT_DEPTHS = frozenset({1, 2, 4, 8})
_VALID_PNG_COLOR_TYPES_BY_DEPTH: dict[int, frozenset[int]] = {
    1: frozenset({0, 3}),
    2: frozenset({0, 3}),
    4: frozenset({0, 3}),
    8: frozenset({0, 2, 3, 4, 6}),
    16: frozenset({0, 2, 4, 6}),
}
_HIGH_BIT_DEPTH_PIL_MODES = frozenset({"I", "I;16", "I;16B", "I;16L", "I;16N", "F", "RGB;16", "RGB;16B", "RGB;16L", "RGBA;16"})


def _sanitize_io_reason(exc: Exception) -> str:
    """Return a concise error detail without leaking local filesystem paths."""
    if isinstance(exc, UnidentifiedImageError):
        return "unidentified image format"
    if isinstance(exc, OSError) and exc.strerror:
        return exc.strerror
    return type(exc).__name__


def _is_valid_png_chunk_type(ctype: bytes) -> bool:
    if len(ctype) != 4:
        return False
    return all((65 <= b <= 90) or (97 <= b <= 122) for b in ctype)


def validate_raw_png_chunks(
    raw_bytes: bytes,
    *,
    integrity_mode: bool,
    allow_16bit: bool = False,
) -> dict[str, Any] | None:
    """Validate raw PNG signature, chunk framing, CRC32 of every chunk, ordering, and IHDR metadata.

    Runs BEFORE Pillow decoding so corrupted chunks, invalid CRCs (e.g., flipped IDAT CRC bit),
    truncated chunks, missing IDAT/IEND, trailing data after IEND, APNG animation chunks, and
    unsupported 16-bit PNGs are deterministically rejected even when Pillow would tolerate them.

    Returns parsed IHDR metadata for PNG-signature payloads, or None if the bytes do not begin
    with the 8-byte PNG signature (allowing Pillow to classify non-PNG/animated formats).
    """
    if len(raw_bytes) < 8 or raw_bytes[:8] != _PNG_SIGNATURE:
        return None

    err_cls = IntegrityError if integrity_mode else ValidationError
    corrupt_code = "corrupted_png" if integrity_mode else "invalid_png_file"

    total_len = len(raw_bytes)
    offset = 8
    chunk_idx = 0
    ihdr_info: dict[str, Any] | None = None
    seen_plte = False
    seen_idat = False
    idat_finished = False
    seen_iend = False
    anim_chunks: set[str] = set()

    while offset < total_len:
        if offset + 12 > total_len:
            raise err_cls(
                corrupt_code,
                "Truncated PNG chunk header or missing trailing CRC.",
            )
        length = struct.unpack_from(">I", raw_bytes, offset)[0]
        if length > 0x7FFFFFFF:
            raise err_cls(
                corrupt_code,
                "PNG chunk declares invalid length exceeding 2^31 - 1.",
            )
        ctype = raw_bytes[offset + 4 : offset + 8]
        if not _is_valid_png_chunk_type(ctype):
            raise err_cls(
                corrupt_code,
                "PNG contains invalid non-ASCII chunk type identifier.",
            )
        ctype_name = ctype.decode("ascii")
        data_start = offset + 8
        data_end = data_start + length
        crc_end = data_end + 4
        if crc_end > total_len:
            raise err_cls(
                corrupt_code,
                f"Truncated PNG chunk '{ctype_name}': declared length {length} exceeds file size.",
                {"chunk": ctype_name},
            )

        cdata = raw_bytes[data_start:data_end]
        stored_crc = struct.unpack_from(">I", raw_bytes, data_end)[0]
        actual_crc = zlib.crc32(ctype + cdata) & 0xFFFFFFFF
        if actual_crc != stored_crc:
            raise err_cls(
                corrupt_code,
                (
                    f"PNG CRC mismatch in chunk '{ctype_name}': "
                    f"expected 0x{actual_crc:08x}, got 0x{stored_crc:08x}."
                ),
                {"chunk": ctype_name},
            )

        if chunk_idx == 0:
            if ctype != b"IHDR" or length != 13:
                raise err_cls(
                    corrupt_code,
                    "Invalid PNG structure: first chunk must be a 13-byte IHDR header.",
                )
            width, height, bit_depth, color_type, compression, filter_method, interlace = (
                struct.unpack(">IIBBBBB", cdata)
            )
            if width <= 0 or height <= 0:
                raise err_cls(
                    "invalid_image_dimensions",
                    "PNG IHDR declares empty or invalid dimensions.",
                )
            if bit_depth not in _VALID_PNG_COLOR_TYPES_BY_DEPTH:
                raise err_cls(
                    "unsupported_png_bit_depth",
                    f"Unsupported PNG bit depth {bit_depth}; only 1, 2, 4, or 8-bit static PNG images are supported.",
                    {"bit_depth": bit_depth, "color_type": color_type},
                )
            if color_type not in _VALID_PNG_COLOR_TYPES_BY_DEPTH[bit_depth]:
                raise err_cls(
                    corrupt_code,
                    f"Invalid PNG IHDR color_type={color_type} for bit_depth={bit_depth}.",
                    {"bit_depth": bit_depth, "color_type": color_type},
                )
            if compression != 0 or filter_method != 0 or interlace not in (0, 1):
                raise err_cls(
                    corrupt_code,
                    "Invalid PNG IHDR compression, filter, or interlace method.",
                )
            ihdr_info = {
                "width": width,
                "height": height,
                "bit_depth": bit_depth,
                "color_type": color_type,
            }
        else:
            if ctype == b"IHDR":
                raise err_cls(corrupt_code, "Duplicate PNG IHDR chunk detected.")

        is_critical = (ctype[0] & 0x20) == 0
        if is_critical and ctype not in (b"IHDR", b"PLTE", b"IDAT", b"IEND"):
            raise err_cls(
                corrupt_code,
                f"Unknown or unsupported critical PNG chunk '{ctype_name}'.",
                {"chunk": ctype_name},
            )

        if ctype == b"PLTE":
            if seen_plte:
                raise err_cls(corrupt_code, "Duplicate PNG PLTE chunk detected.")
            if seen_idat:
                raise err_cls(corrupt_code, "PNG PLTE chunk appeared after IDAT.")
            assert ihdr_info is not None
            if ihdr_info["color_type"] in (0, 4):
                raise err_cls(
                    corrupt_code,
                    "PNG PLTE chunk is invalid for grayscale color type.",
                )
            if length == 0 or length % 3 != 0 or length > 768:
                raise err_cls(corrupt_code, f"PNG PLTE chunk has invalid length {length}.")
            seen_plte = True

        if ctype == b"IDAT":
            if idat_finished:
                raise err_cls(corrupt_code, "PNG IDAT chunks must appear consecutively.")
            seen_idat = True
        elif seen_idat:
            idat_finished = True

        if ctype in _PNG_ANIMATION_CHUNKS:
            anim_chunks.add(ctype_name)

        if ctype == b"IEND":
            if length != 0:
                raise err_cls(corrupt_code, "PNG IEND chunk must have zero length.")
            seen_iend = True
            offset = crc_end
            if offset != total_len:
                raise err_cls(
                    corrupt_code,
                    f"Trailing data ({total_len - offset} byte(s)) detected after PNG IEND chunk.",
                )
            break

        offset = crc_end
        chunk_idx += 1

    if ihdr_info is None:
        raise err_cls(corrupt_code, "PNG header (IHDR) is truncated or incomplete.")
    if not seen_iend:
        raise err_cls(corrupt_code, "PNG file is missing required IEND terminator chunk.")
    if not seen_idat:
        raise err_cls(corrupt_code, "PNG file is missing required IDAT image data chunk.")
    if ihdr_info["color_type"] == 3 and not seen_plte:
        raise err_cls(corrupt_code, "Indexed-color PNG (color_type=3) is missing required PLTE chunk.")

    if anim_chunks:
        raise err_cls(
            "animated_png_unsupported",
            (
                "Animated PNG (APNG / multi-frame PNG) is not supported because static RGBA "
                "processing would drop frames; export a static single-frame PNG instead."
            ),
            {"animation_chunks": sorted(anim_chunks)},
        )

    if not allow_16bit and ihdr_info["bit_depth"] == 16:
        raise err_cls(
            "unsupported_png_bit_depth",
            (
                "16-bit PNG images (including 16-bit grayscale, grayscale+alpha, RGB, and RGBA) "
                "are not supported because 8-bit RGBA conversion would lose precision and map "
                "distinct original pixel values to the same 8-bit value; export an 8-bit (or lower) "
                "static single-frame PNG instead."
            ),
            {"bit_depth": ihdr_info["bit_depth"], "color_type": ihdr_info["color_type"]},
        )

    return ihdr_info


def _inspect_raw_png_structure(
    raw_bytes: bytes,
    *,
    integrity_mode: bool,
) -> dict[str, Any] | None:
    """Validate raw PNG chunks, CRCs, APNG absence, and 8-bit-or-lower IHDR BEFORE Pillow decoding."""
    return validate_raw_png_chunks(raw_bytes, integrity_mode=integrity_mode, allow_16bit=False)


def _check_static_png_image(
    img: Image.Image,
    *,
    ihdr_info: dict[str, Any] | None,
    integrity_mode: bool,
) -> None:
    """Reject non-PNG, animated, multi-frame, or high-bit-depth formats BEFORE RGBA conversion."""
    err_cls = IntegrityError if integrity_mode else ValidationError
    is_animated = bool(getattr(img, "is_animated", False))
    n_frames = int(getattr(img, "n_frames", 1))
    if img.format != "PNG":
        if is_animated or n_frames > 1:
            raise err_cls(
                "animated_image_unsupported",
                (
                    f"Animated or multi-frame {img.format or 'unknown'} images are not supported "
                    "(static RGBA processing would drop frames); export a static single-frame PNG."
                ),
                {"format": img.format, "n_frames": n_frames},
            )
        raise err_cls(
            "invalid_png_format" if integrity_mode else "unsupported_image_format",
            f"Expected static single-frame PNG image, got {img.format or 'unknown'}.",
            {"format": img.format},
        )
    if ihdr_info is None:
        raise err_cls(
            "corrupted_png" if integrity_mode else "invalid_png_file",
            "PNG image is missing a valid raw PNG signature and IHDR header.",
        )
    if is_animated or n_frames > 1:
        raise err_cls(
            "animated_png_unsupported",
            (
                "Animated PNG (APNG / multi-frame PNG) is not supported because static RGBA "
                "processing would drop frames; export a static single-frame PNG instead."
            ),
            {"n_frames": n_frames},
        )
    if img.mode in _HIGH_BIT_DEPTH_PIL_MODES or img.mode.startswith(("I;", "I", "F")):
        raise err_cls(
            "unsupported_png_bit_depth",
            (
                f"High-bit-depth image mode '{img.mode}' is not supported; "
                "export an 8-bit static single-frame PNG instead."
            ),
            {"mode": img.mode},
        )


@dataclasses.dataclass(frozen=True)
class EditRect:
    """Editable rectangle (x, y, w, h) in pixel coordinates."""

    x: int
    y: int
    w: int
    h: int

    def to_dict(self) -> dict[str, int]:
        return {"x": self.x, "y": self.y, "w": self.w, "h": self.h}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> EditRect:
        return cls(
            x=int(data["x"]),
            y=int(data["y"]),
            w=int(data["w"]),
            h=int(data["h"]),
        )

    @classmethod
    def parse(cls, spec: str) -> EditRect:
        if not isinstance(spec, str) or not spec.strip():
            raise ValidationError(
                "invalid_edit_rect",
                "edit-rect must be a non-empty string formatted as 'x,y,w,h' (4 integers).",
                {"value": spec},
            )
        parts = [p.strip() for p in spec.split(",")]
        if len(parts) != 4:
            raise ValidationError(
                "invalid_edit_rect",
                "edit-rect must be formatted as 'x,y,w,h' (4 integers).",
                {"value": spec},
            )
        try:
            x, y, w, h = (int(p) for p in parts)
        except ValueError as exc:
            raise ValidationError(
                "invalid_edit_rect",
                "edit-rect values must all be integers: 'x,y,w,h'.",
                {"value": spec},
            ) from exc
        if x < 0 or y < 0 or w <= 0 or h <= 0:
            raise ValidationError(
                "invalid_edit_rect",
                "edit-rect requires x >= 0, y >= 0, w > 0, h > 0.",
                {"x": x, "y": y, "w": w, "h": h},
            )
        return cls(x=x, y=y, w=w, h=h)

    def validate_within(self, width: int, height: int) -> None:
        if self.x < 0 or self.y < 0 or self.w <= 0 or self.h <= 0:
            raise ValidationError(
                "invalid_edit_rect",
                "edit-rect requires x >= 0, y >= 0, w > 0, h > 0.",
                self.to_dict(),
            )
        if self.x + self.w > width or self.y + self.h > height:
            raise ValidationError(
                "edit_rect_out_of_bounds",
                (
                    f"edit-rect ({self.x},{self.y},{self.w},{self.h}) exceeds "
                    f"baseline image bounds ({width}x{height})."
                ),
                {"edit_rect": self.to_dict(), "width": width, "height": height},
            )

    @property
    def box(self) -> tuple[int, int, int, int]:
        return (self.x, self.y, self.x + self.w, self.y + self.h)


@dataclasses.dataclass(frozen=True)
class ImageDigest:
    """Verified PNG metadata and pixel-content digests."""

    width: int
    height: int
    source_mode: str
    file_sha256: str
    rgba_sha256: str


@dataclasses.dataclass(frozen=True)
class ProtectedRegionReport:
    """Pixel-exact RGBA comparison report outside vs inside edit_rect."""

    width: int
    height: int
    edit_rect: EditRect
    protected_total_pixels: int
    protected_changed_pixels: int
    inside_changed_pixels: int
    max_outside_delta: int
    outside_diff_bbox: tuple[int, int, int, int] | None

    @property
    def passed(self) -> bool:
        return self.protected_changed_pixels == 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "width": self.width,
            "height": self.height,
            "edit_rect": self.edit_rect.to_dict(),
            "protected_total_pixels": self.protected_total_pixels,
            "protected_changed_pixels": self.protected_changed_pixels,
            "inside_changed_pixels": self.inside_changed_pixels,
            "max_outside_delta": self.max_outside_delta,
            "outside_diff_bbox": list(self.outside_diff_bbox)
            if self.outside_diff_bbox is not None
            else None,
            "passed": self.passed,
        }


def compute_rgba_sha256(rgba_image: Image.Image) -> str:
    """Compute SHA-256 of dimensions + exact RGBA pixel buffer."""
    if rgba_image.mode in _HIGH_BIT_DEPTH_PIL_MODES or rgba_image.mode.startswith(("I;", "I", "F")):
        raise ValidationError(
            "unsupported_png_bit_depth",
            f"High-bit-depth image mode '{rgba_image.mode}' cannot be losslessly converted to 8-bit RGBA.",
            {"mode": rgba_image.mode},
        )
    if rgba_image.mode != "RGBA":
        rgba_image = rgba_image.convert("RGBA")
    width, height = rgba_image.size
    header = f"RGBA:{width}x{height}:".encode("ascii")
    return sha256_bytes(header + rgba_image.tobytes())


def inspect_png_bytes(raw_bytes: bytes, *, label: str = "image.png") -> ImageDigest:
    """Verify an 8-bit (or lower) static single-frame PNG payload and compute file + RGBA digests."""
    file_sha = sha256_bytes(raw_bytes)
    ihdr_info = _inspect_raw_png_structure(raw_bytes, integrity_mode=False)
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            _check_static_png_image(img, ihdr_info=ihdr_info, integrity_mode=False)
            img.load()
            source_mode = img.mode
            rgba = img.convert("RGBA")
            rgba.load()
            width, height = rgba.size
            if width <= 0 or height <= 0:
                raise ValidationError("invalid_image_dimensions", "Image has empty dimensions.")
            if ihdr_info is not None and (
                width != ihdr_info["width"] or height != ihdr_info["height"]
            ):
                raise ValidationError(
                    "invalid_png_file",
                    f"PNG decoded dimensions do not match IHDR header for {label}.",
                )
            rgba_sha = compute_rgba_sha256(rgba)
    except ValidationError:
        raise
    except Image.DecompressionBombError as exc:
        raise ValidationError(
            "image_decompression_bomb",
            f"Image {label} exceeds safe pixel decompression limits.",
        ) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, TypeError, OverflowError, struct.error) as exc:
        raise ValidationError(
            "invalid_png_file",
            f"Unable to decode PNG file {label}: {_sanitize_io_reason(exc)}",
        ) from exc
    return ImageDigest(
        width=width,
        height=height,
        source_mode=source_mode,
        file_sha256=file_sha,
        rgba_sha256=rgba_sha,
    )


def read_and_inspect_png(path: Path) -> tuple[bytes, ImageDigest]:
    """Read a PNG file once into memory and validate those exact bytes (eliminates TOCTOU)."""
    if not path.is_file():
        raise ValidationError("image_not_found", f"PNG file not found: {path.name}")
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise ValidationError(
            "invalid_png_file",
            f"Unable to read PNG file {path.name}: {_sanitize_io_reason(exc)}",
        ) from exc
    return raw_bytes, inspect_png_bytes(raw_bytes, label=path.name)


def inspect_png(path: Path) -> ImageDigest:
    """Verify a static single-frame 8-bit PNG file is readable and compute file + RGBA digests."""
    _, digest = read_and_inspect_png(path)
    return digest


def load_rgba_png_bytes(raw_bytes: bytes, *, label: str = "image.png") -> Image.Image:
    """Decode verified static single-frame 8-bit PNG bytes into an in-memory RGBA Image."""
    ihdr_info = _inspect_raw_png_structure(raw_bytes, integrity_mode=True)
    try:
        with Image.open(io.BytesIO(raw_bytes)) as img:
            _check_static_png_image(img, ihdr_info=ihdr_info, integrity_mode=True)
            img.load()
            rgba = img.convert("RGBA")
            rgba.load()
            _ = rgba.tobytes()
            if ihdr_info is not None and (
                rgba.size[0] != ihdr_info["width"] or rgba.size[1] != ihdr_info["height"]
            ):
                raise IntegrityError(
                    "corrupted_png",
                    f"Stored PNG {label} decoded dimensions do not match IHDR header.",
                )
            return rgba
    except IntegrityError:
        raise
    except Image.DecompressionBombError as exc:
        raise IntegrityError(
            "image_decompression_bomb",
            f"Stored PNG {label} exceeds safe pixel decompression limits.",
        ) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, TypeError, OverflowError, struct.error) as exc:
        raise IntegrityError(
            "corrupted_png",
            f"Failed to decode stored PNG {label}: {_sanitize_io_reason(exc)}",
        ) from exc


def load_rgba_png(path: Path) -> Image.Image:
    """Load a verified static single-frame 8-bit PNG file as an in-memory RGBA Image."""
    if not path.is_file():
        raise IntegrityError("image_missing", f"PNG file missing: {path.name}")
    try:
        raw_bytes = path.read_bytes()
    except OSError as exc:
        raise IntegrityError(
            "corrupted_png",
            f"Failed to read stored PNG {path.name}: {_sanitize_io_reason(exc)}",
        ) from exc
    return load_rgba_png_bytes(raw_bytes, label=path.name)


def render_stripped_png_bytes(src_path: Path) -> tuple[bytes, ImageDigest]:
    """Decode a verified static PNG and emit metadata-stripped RGBA PNG bytes in memory.

    Only essential PNG chunks (IHDR/IDAT/IEND) are emitted; textual metadata,
    EXIF, ICC profiles, timestamps, and comments are discarded.
    """
    rgba = load_rgba_png(src_path)
    expected_rgba_sha = compute_rgba_sha256(rgba)
    clean = Image.frombytes("RGBA", rgba.size, rgba.tobytes())
    buf = io.BytesIO()
    clean.save(buf, format="PNG")
    raw_out = buf.getvalue()
    digest = inspect_png_bytes(raw_out, label="stripped.png")
    if digest.rgba_sha256 != expected_rgba_sha:
        raise IntegrityError(
            "metadata_strip_pixel_mismatch",
            "Metadata-stripped PNG RGBA pixel digest differed from source image.",
        )
    return raw_out, digest


def write_stripped_png(src_path: Path, dst_path: Path) -> ImageDigest:
    """Write a metadata-stripped RGBA PNG exclusively to a brand-new path (no overwrite/symlink).

    Only essential PNG chunks (IHDR/IDAT/IEND) are emitted; textual metadata,
    EXIF, ICC profiles, timestamps, and comments are discarded.
    """
    if dst_path.is_symlink():
        raise ValidationError(
            "output_is_symlink",
            f"Refusing to write stripped PNG through symlink path: {dst_path.name}.",
        )
    if dst_path.exists():
        raise ValidationError(
            "output_file_exists",
            f"Refusing to overwrite existing PNG path: {dst_path.name}.",
        )
    raw_out, expected_digest = render_stripped_png_bytes(src_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(dst_path), open_flags, 0o644)
    except FileExistsError as exc:
        raise ValidationError(
            "output_file_exists",
            f"Refusing to overwrite existing PNG file: {dst_path.name}.",
        ) from exc
    except OSError as exc:
        raise ValidationError(
            "output_write_failed",
            f"Unable to create stripped PNG {dst_path.name}: {_sanitize_io_reason(exc)}",
        ) from exc
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw_out)
    except Exception:
        dst_path.unlink(missing_ok=True)
        raise

    digest = inspect_png(dst_path)
    if (
        digest.file_sha256 != expected_digest.file_sha256
        or digest.rgba_sha256 != expected_digest.rgba_sha256
    ):
        raise IntegrityError(
            "metadata_strip_pixel_mismatch",
            "Metadata-stripped PNG RGBA pixel digest differed from source image.",
        )
    return digest


def compare_protected_region(
    baseline_path: Path,
    candidate_path: Path,
    edit_rect: EditRect,
) -> tuple[ProtectedRegionReport, Image.Image]:
    """Compare baseline and candidate pixel-by-pixel in RGBA outside edit_rect.

    Returns `(report, outside_diff_mask)` where `outside_diff_mask` is an "L"
    image whose pixel value is `max(|dR|, |dG|, |dB|, |dA|)` outside `edit_rect`
    and 0 inside `edit_rect`.
    """
    base = load_rgba_png(baseline_path)
    cand = load_rgba_png(candidate_path)
    if base.size != cand.size:
        raise ValidationError(
            "dimension_mismatch",
            (
                f"Candidate dimensions {cand.size[0]}x{cand.size[1]} do not match "
                f"baseline dimensions {base.size[0]}x{base.size[1]}."
            ),
            {
                "baseline_size": list(base.size),
                "candidate_size": list(cand.size),
            },
        )
    width, height = base.size
    edit_rect.validate_within(width, height)

    diff_rgba = ImageChops.difference(base, cand)
    r_band, g_band, b_band, a_band = diff_rgba.split()
    any_channel_diff = ImageChops.lighter(
        ImageChops.lighter(r_band, g_band),
        ImageChops.lighter(b_band, a_band),
    )

    outside_diff = any_channel_diff.copy()
    outside_diff.paste(0, edit_rect.box)
    outside_hist = outside_diff.histogram()
    outside_changed = sum(outside_hist[1:])
    max_outside_delta = max((idx for idx, count in enumerate(outside_hist) if count > 0), default=0)
    outside_bbox = outside_diff.getbbox()

    inside_diff = any_channel_diff.crop(edit_rect.box)
    inside_changed = sum(inside_diff.histogram()[1:])

    protected_total = width * height - (edit_rect.w * edit_rect.h)
    report = ProtectedRegionReport(
        width=width,
        height=height,
        edit_rect=edit_rect,
        protected_total_pixels=protected_total,
        protected_changed_pixels=outside_changed,
        inside_changed_pixels=inside_changed,
        max_outside_delta=max_outside_delta,
        outside_diff_bbox=outside_bbox,
    )
    return report, outside_diff


def _validate_new_png_output_path(
    output_path: Path,
    *,
    source_paths: Sequence[Path],
    forbidden_roots: Sequence[Path],
) -> None:
    """Ensure restore output targets a brand-new .png path outside protected workspace roots."""
    if output_path.is_symlink():
        raise ValidationError(
            "output_is_symlink",
            f"Refusing to write restored PNG through symlink path: {output_path.name}. Choose a new .png file path.",
        )
    if output_path.exists():
        raise ValidationError(
            "output_file_exists",
            f"Refusing to overwrite existing output path: {output_path.name}. Choose a brand-new .png file path.",
        )
    if output_path.suffix.lower() != ".png":
        raise ValidationError(
            "invalid_output_extension",
            f"Restored output path must end with '.png', got: {output_path.name}",
        )
    if output_path.parent.exists() and not output_path.parent.is_dir():
        raise ValidationError(
            "invalid_output_parent",
            f"Output parent path is not a directory: {output_path.parent.name}",
        )
    resolved_out = output_path.resolve()
    for root in forbidden_roots:
        resolved_root = root.resolve()
        if resolved_out == resolved_root or resolved_out.is_relative_to(resolved_root):
            raise ValidationError(
                "output_inside_workspace",
                "Refusing to write restored PNG inside the workspace directory (protects database, blobs, and stored originals).",
            )
    resolved_sources = {p.resolve() for p in source_paths}
    if resolved_out in resolved_sources:
        raise ValidationError(
            "output_matches_source",
            "Refusing to write restored PNG over baseline or candidate source image.",
        )


def restore_outside_edit_rect(
    baseline_path: Path,
    candidate_path: Path,
    edit_rect: EditRect,
    output_path: Path,
    *,
    forbidden_roots: Sequence[Path] = (),
) -> tuple[ImageDigest, ProtectedRegionReport]:
    """Composite candidate pixels inside edit_rect onto baseline pixels outside edit_rect.

    Writes exclusively to a brand-new .png file outside protected workspace roots
    (never overwrites existing files or follows symlinks), replaces all 4 RGBA channels
    directly inside edit_rect (no alpha blending), and verifies zero out-of-bounds diff.
    """
    _validate_new_png_output_path(
        output_path,
        source_paths=(baseline_path, candidate_path),
        forbidden_roots=forbidden_roots,
    )
    base = load_rgba_png(baseline_path)
    cand = load_rgba_png(candidate_path)
    if base.size != cand.size:
        raise ValidationError(
            "dimension_mismatch",
            (
                f"Candidate dimensions {cand.size[0]}x{cand.size[1]} do not match "
                f"baseline dimensions {base.size[0]}x{base.size[1]}."
            ),
            {
                "baseline_size": list(base.size),
                "candidate_size": list(cand.size),
            },
        )
    width, height = base.size
    edit_rect.validate_within(width, height)

    restored = base.copy()
    patch = cand.crop(edit_rect.box)
    # No mask argument: exact 4-channel RGBA copy inside edit_rect.
    restored.paste(patch, (edit_rect.x, edit_rect.y))

    clean = Image.frombytes("RGBA", restored.size, restored.tobytes())
    output_path.parent.mkdir(parents=True, exist_ok=True)
    open_flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(output_path), open_flags, 0o644)
    except FileExistsError as exc:
        raise ValidationError(
            "output_file_exists",
            f"Refusing to overwrite existing output file: {output_path.name}.",
        ) from exc
    except OSError as exc:
        raise ValidationError(
            "output_write_failed",
            f"Unable to create new restored PNG {output_path.name}: {_sanitize_io_reason(exc)}",
        ) from exc
    try:
        with os.fdopen(fd, "wb") as handle:
            clean.save(handle, format="PNG")
    except Exception:
        output_path.unlink(missing_ok=True)
        raise

    digest = inspect_png(output_path)
    report, _ = compare_protected_region(baseline_path, output_path, edit_rect)
    if not report.passed:
        raise IntegrityError(
            "restoration_verification_failed",
            "Restored image unexpectedly retained out-of-bounds pixel changes.",
            report.to_dict(),
        )
    return digest, report
