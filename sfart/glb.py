"""Pure-stdlib + Pillow limited read-only precheck for self-contained uncompressed GLB (glTF 2.0) files.

Important boundary:
This module performs a LIMITED read-only precheck ONLY (container framing,
strict JSON chunk parsing, self-containment, uncompressed non-sparse
POSITION/indices/accessor alignment & bounds, POSITION min/max vs actual finite
float vertex bounds, sampler/texture source & material texture index links,
acyclic node hierarchy, active scene mesh instance presence, and embedded PNG
chunk/CRC + PNG/JPEG pixel decoding). It is NOT a full glTF 2.0 specification
validator, explicitly returns `unsupported` (non-zero) for unsupported features
such as sparse accessors or compression extensions, and NEVER certifies visual
quality, hand/anatomy correctness, proportions, texture appearance, or art approval.
"""

from __future__ import annotations

import base64
import dataclasses
import io
import json
import math
import struct
from pathlib import Path
from typing import Any

from PIL import Image, UnidentifiedImageError

from sfart.db import sha256_bytes
from sfart.errors import ValidationError
from sfart.imaging import validate_raw_png_chunks

GLB_MAGIC = b"glTF"
GLB_VERSION = 2
CHUNK_TYPE_JSON = 0x4E4F534A  # "JSON"
CHUNK_TYPE_BIN = 0x004E4942   # "BIN\0"
PRECHECK_SCOPE = "limited_readonly_self_contained_uncompressed_glb"
MAX_GLB_IMAGE_PIXELS = 64_000_000

_VALID_SAMPLER_MAG_FILTERS = frozenset({9728, 9729})
_VALID_SAMPLER_MIN_FILTERS = frozenset({9728, 9729, 9984, 9985, 9986, 9987})
_VALID_SAMPLER_WRAPS = frozenset({33071, 33648, 10497})
_VALID_ALPHA_MODES = frozenset({"OPAQUE", "MASK", "BLEND"})

_UNSUPPORTED_EXTENSION_NAMES = frozenset(
    {
        "KHR_draco_mesh_compression",
        "EXT_meshopt_compression",
        "KHR_mesh_quantization",
        "KHR_texture_basisu",
        "EXT_texture_webp",
    }
)
_UNSUPPORTED_EXTENSION_MARKERS = (
    "compression",
    "draco",
    "meshopt",
    "quantization",
    "basisu",
    "ktx",
)

_TOP_LEVEL_ARRAY_FIELDS = (
    "buffers",
    "bufferViews",
    "accessors",
    "meshes",
    "nodes",
    "scenes",
    "images",
    "materials",
    "textures",
    "samplers",
    "skins",
    "animations",
    "cameras",
)

COMPONENT_SIZES: dict[int, int] = {
    5120: 1,  # BYTE
    5121: 1,  # UNSIGNED_BYTE
    5122: 2,  # SHORT
    5123: 2,  # UNSIGNED_SHORT
    5125: 4,  # UNSIGNED_INT
    5126: 4,  # FLOAT
}

TYPE_COMPONENT_COUNTS: dict[str, int] = {
    "SCALAR": 1,
    "VEC2": 2,
    "VEC3": 3,
    "VEC4": 4,
    "MAT2": 4,
    "MAT3": 9,
    "MAT4": 16,
}

INDEX_UNPACK_FORMATS: dict[int, tuple[str, int]] = {
    5121: ("<B", 1),
    5123: ("<H", 2),
    5125: ("<I", 4),
}

GLB_APPROVAL_DISCLAIMER = (
    "Limited read-only GLB precheck verifies container framing, strict JSON decoding, "
    "self-containment, uncompressed non-sparse POSITION/indices/accessor alignment and "
    "buffer bounds, POSITION min/max declarations against actual finite float vertex "
    "bounds, sampler/texture source and material texture index links, acyclic node "
    "hierarchy, active scene mesh instance presence, and embedded PNG chunk/CRC plus "
    "PNG/JPEG pixel decoding ONLY. It is NOT full glTF 2.0 specification validation, "
    "rejects unsupported features (sparse accessors, compression/quantization extensions, "
    "non-PNG/JPEG textures) as unsupported, and NEVER certifies visual art quality, "
    "hand/finger anatomy, proportions, UV/material appearance, or rigging quality. "
    "Actual rendered PNGs must undergo dual blind review."
)

UNVERIFIED_3D_ITEMS: list[dict[str, str]] = [
    {
        "id": "visual_silhouette_and_proportions",
        "description": "Overall silhouette, proportions, and fidelity to approved 2D concept art (requires rendered PNG blind review).",
    },
    {
        "id": "hand_and_anatomy_correctness",
        "description": "Hands, fingers, facial features, and anatomical correctness (GLB readability never proves anatomy/art approval).",
    },
    {
        "id": "material_shader_and_texture_appearance",
        "description": "Final PBR shading, roughness/metallic balance, color calibration, and texture seams in target renderer.",
    },
    {
        "id": "uv_distortion_and_normal_seams",
        "description": "UV stretching, overlapping shells, or normal-map seam artifacts.",
    },
    {
        "id": "rigging_and_deformation",
        "description": "Skeleton joint alignment, skin weight painting, and animation deformation under motion.",
    },
    {
        "id": "runtime_lighting_and_lod",
        "description": "In-engine lighting response, shadow casting, collision bounds, and LOD transitions.",
    },
]


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _is_finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _is_finite_float32_representable(value: Any) -> bool:
    if not _is_finite_number(value):
        return False
    try:
        packed = struct.pack("<f", float(value))
        unpacked = struct.unpack("<f", packed)[0]
    except (OverflowError, struct.error):
        return False
    return math.isfinite(unpacked)


def _strict_glb_json_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"Duplicate JSON key '{key}' in GLB JSON chunk.")
        obj[key] = value
    return obj


def _reject_glb_json_constant(token: str) -> Any:
    raise ValueError(f"Unsupported non-standard JSON constant '{token}' in GLB JSON chunk.")


@dataclasses.dataclass(frozen=True)
class GlbInspectionResult:
    """Result of limited read-only GLB precheck."""

    valid: bool
    structure_status: str
    art_approval_status: str
    file_sha256: str | None
    byte_length: int
    errors: list[dict[str, str]]
    summary: dict[str, Any] | None
    unverified_items: list[dict[str, str]]
    disclaimer: str = GLB_APPROVAL_DISCLAIMER
    precheck_scope: str = PRECHECK_SCOPE

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.valid,
            "valid_structure": self.valid,
            "structure_status": self.structure_status,
            "art_approval_status": self.art_approval_status,
            "precheck_scope": self.precheck_scope,
            "file_sha256": self.file_sha256,
            "byte_length": self.byte_length,
            "errors": self.errors,
            "summary": self.summary,
            "unverified_items": self.unverified_items,
            "disclaimer": self.disclaimer,
        }


def _accessor_element_size(acc_type: str, comp_type: int) -> int:
    comp_size = COMPONENT_SIZES[comp_type]
    # glTF 2.0 section 3.6.2.4 matrix column 4-byte alignment rules.
    if acc_type == "MAT2" and comp_size == 1:
        return 8
    if acc_type == "MAT3" and comp_size == 1:
        return 12
    if acc_type == "MAT3" and comp_size == 2:
        return 24
    return TYPE_COMPONENT_COUNTS[acc_type] * comp_size


def _decode_data_uri(uri: str) -> tuple[str, bytes | None]:
    if not isinstance(uri, str) or not uri.startswith("data:"):
        return "", None
    comma_idx = uri.find(",")
    if comma_idx < 0:
        return "", None
    header = uri[5:comma_idx]
    payload = uri[comma_idx + 1 :]
    if ";base64" not in header.lower():
        return "", None
    media_type = header.split(";", 1)[0].strip().lower()
    try:
        return media_type, base64.b64decode(payload, validate=True)
    except Exception:
        return media_type, None


def _fail(
    errors: list[dict[str, str]],
    *,
    file_sha256: str | None,
    byte_length: int,
    structure_status: str = "corrupted",
    art_approval_status: str = "blocked_corrupted_glb",
) -> GlbInspectionResult:
    return GlbInspectionResult(
        valid=False,
        structure_status=structure_status,
        art_approval_status=art_approval_status,
        file_sha256=file_sha256,
        byte_length=byte_length,
        errors=errors,
        summary=None,
        unverified_items=list(UNVERIFIED_3D_ITEMS),
    )


def _check_object_extensions(
    obj: dict[str, Any],
    location: str,
    errors: list[dict[str, str]],
    unsupported_errors: list[dict[str, str]],
) -> bool:
    """Return True if object declares any non-empty extensions (outside precheck scope)."""
    if "extensions" not in obj:
        return False
    exts = obj["extensions"]
    if not isinstance(exts, dict):
        errors.append(
            {
                "code": "invalid_extensions_field",
                "message": f"{location}.extensions must be a JSON object.",
            }
        )
        return False
    if exts:
        ext_names = ", ".join(sorted(str(k) for k in exts.keys()))
        unsupported_errors.append(
            {
                "code": "unsupported_data_extension",
                "message": (
                    f"{location} uses glTF extension(s) [{ext_names}], which are outside "
                    "this limited read-only precheck scope."
                ),
            }
        )
        return True
    return False


def _validate_numeric_vector(
    obj: dict[str, Any],
    field: str,
    expected_len: int,
    location: str,
    errors: list[dict[str, str]],
) -> bool:
    if field not in obj:
        return False
    val = obj[field]
    if not isinstance(val, list) or len(val) != expected_len or not all(_is_finite_number(x) for x in val):
        errors.append(
            {
                "code": f"invalid_{field}",
                "message": f"{location}.{field} must be a list of {expected_len} finite numbers.",
            }
        )
        return False
    return True


def read_and_inspect_glb(path: Path) -> tuple[bytes | None, GlbInspectionResult]:
    """Read a GLB file once into memory and perform limited read-only precheck on those exact bytes."""
    if not path.is_file():
        return None, _fail(
            [{"code": "file_not_found", "message": f"GLB file not found: {path.name}"}],
            file_sha256=None,
            byte_length=0,
        )

    try:
        raw = path.read_bytes()
    except OSError as exc:
        return None, _fail(
            [
                {
                    "code": "file_unreadable",
                    "message": f"Failed to read GLB file {path.name}: {exc.strerror or type(exc).__name__}",
                }
            ],
            file_sha256=None,
            byte_length=0,
        )

    return raw, inspect_glb_bytes(raw)


def inspect_glb(path: Path) -> GlbInspectionResult:
    """Run a limited read-only structural precheck on a self-contained uncompressed GLB 2.0 file."""
    _, result = read_and_inspect_glb(path)
    return result


def inspect_glb_bytes(raw: bytes) -> GlbInspectionResult:
    """Run a limited read-only structural precheck on raw GLB bytes in memory."""
    errors: list[dict[str, str]] = []
    unsupported_errors: list[dict[str, str]] = []

    file_sha = sha256_bytes(raw)
    byte_length = len(raw)

    if byte_length < 12:
        return _fail(
            [{"code": "glb_header_truncated", "message": "File is smaller than 12-byte GLB header."}],
            file_sha256=file_sha,
            byte_length=byte_length,
        )

    magic = raw[0:4]
    version, declared_length = struct.unpack_from("<II", raw, 4)

    if magic != GLB_MAGIC:
        errors.append(
            {"code": "invalid_glb_magic", "message": f"Expected magic b'glTF', got {magic!r}."}
        )
    if version != GLB_VERSION:
        errors.append(
            {"code": "unsupported_glb_version", "message": f"Expected GLB version 2, got {version}."}
        )
    if declared_length != byte_length:
        errors.append(
            {
                "code": "glb_length_mismatch",
                "message": (
                    f"GLB header declared length {declared_length} bytes, "
                    f"but actual file size is {byte_length} bytes."
                ),
            }
        )
    if errors:
        return _fail(errors, file_sha256=file_sha, byte_length=byte_length)

    # Parse GLB chunks.
    offset = 12
    json_chunk: bytes | None = None
    bin_chunk: bytes | None = None
    chunk_index = 0

    while offset < byte_length:
        if offset + 8 > byte_length:
            errors.append(
                {"code": "truncated_chunk_header", "message": f"Truncated chunk header at offset {offset}."}
            )
            break
        chunk_len, chunk_type = struct.unpack_from("<II", raw, offset)
        offset += 8
        if chunk_len % 4 != 0:
            errors.append(
                {
                    "code": "unaligned_chunk_length",
                    "message": f"Chunk {chunk_index} length {chunk_len} is not 4-byte aligned.",
                }
            )
            break
        if offset + chunk_len > byte_length:
            errors.append(
                {
                    "code": "truncated_chunk_body",
                    "message": f"Chunk {chunk_index} extends past end of file.",
                }
            )
            break
        chunk_data = raw[offset : offset + chunk_len]
        offset += chunk_len

        if chunk_index == 0:
            if chunk_type != CHUNK_TYPE_JSON:
                errors.append(
                    {
                        "code": "first_chunk_not_json",
                        "message": f"First GLB chunk must be JSON (0x4E4F534A), got 0x{chunk_type:08X}.",
                    }
                )
                break
            json_chunk = chunk_data
        elif chunk_type == CHUNK_TYPE_JSON:
            errors.append({"code": "duplicate_json_chunk", "message": "Duplicate JSON chunk detected."})
            break
        elif chunk_type == CHUNK_TYPE_BIN:
            if bin_chunk is not None:
                errors.append({"code": "duplicate_bin_chunk", "message": "Duplicate BIN chunk detected."})
                break
            bin_chunk = chunk_data
        else:
            unsupported_errors.append(
                {
                    "code": "unsupported_glb_chunk",
                    "message": f"GLB contains unsupported chunk type 0x{chunk_type:08X} at chunk {chunk_index}.",
                }
            )
        chunk_index += 1

    if json_chunk is None and not errors:
        errors.append({"code": "missing_json_chunk", "message": "GLB file contains no JSON chunk."})
    if errors:
        return _fail(errors + unsupported_errors, file_sha256=file_sha, byte_length=byte_length)

    assert json_chunk is not None
    try:
        gltf = json.loads(
            json_chunk.decode("utf-8"),
            object_pairs_hook=_strict_glb_json_pairs,
            parse_constant=_reject_glb_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, RecursionError, ValueError) as exc:
        return _fail(
            [{"code": "invalid_json_chunk", "message": f"JSON chunk failed UTF-8/strict JSON decoding: {exc}"}],
            file_sha256=file_sha,
            byte_length=byte_length,
        )

    if not isinstance(gltf, dict):
        return _fail(
            [{"code": "invalid_gltf_root", "message": "glTF JSON chunk root must be an object."}],
            file_sha256=file_sha,
            byte_length=byte_length,
        )

    # Validate asset metadata.
    asset = gltf.get("asset")
    if not isinstance(asset, dict) or not isinstance(asset.get("version"), str):
        errors.append({"code": "missing_asset_version", "message": "glTF asset.version string is required."})
    elif not asset["version"].startswith("2."):
        errors.append(
            {
                "code": "unsupported_gltf_version",
                "message": f"Expected glTF 2.x asset.version, got '{asset['version']}'.",
            }
        )
    if isinstance(asset, dict) and "minVersion" in asset:
        min_ver = asset["minVersion"]
        if not isinstance(min_ver, str):
            errors.append({"code": "invalid_asset_min_version", "message": "asset.minVersion must be a string."})
        elif min_ver != "2.0":
            unsupported_errors.append(
                {
                    "code": "unsupported_gltf_min_version",
                    "message": f"glTF asset.minVersion '{min_ver}' is outside this 2.0 precheck scope.",
                }
            )

    # Validate top-level extensions declarations.
    has_unsupported_top_extension = False
    if "extensionsRequired" in gltf:
        ext_req = gltf["extensionsRequired"]
        if not isinstance(ext_req, list) or not all(isinstance(x, str) for x in ext_req):
            errors.append(
                {
                    "code": "invalid_extensions_required",
                    "message": "'extensionsRequired' must be a list of extension name strings.",
                }
            )
        elif ext_req:
            has_unsupported_top_extension = True
            unsupported_errors.append(
                {
                    "code": "unsupported_required_extension",
                    "message": (
                        f"GLB requires glTF extension(s) not supported by this read-only precheck: "
                        f"{', '.join(ext_req)}."
                    ),
                }
            )

    if "extensionsUsed" in gltf:
        ext_used = gltf["extensionsUsed"]
        if not isinstance(ext_used, list) or not all(isinstance(x, str) for x in ext_used):
            errors.append(
                {
                    "code": "invalid_extensions_used",
                    "message": "'extensionsUsed' must be a list of extension name strings.",
                }
            )
        else:
            for ext_name in ext_used:
                lower = ext_name.lower()
                if ext_name in _UNSUPPORTED_EXTENSION_NAMES or any(
                    m in lower for m in _UNSUPPORTED_EXTENSION_MARKERS
                ):
                    has_unsupported_top_extension = True
                    unsupported_errors.append(
                        {
                            "code": "unsupported_extension",
                            "message": (
                                f"GLB uses unsupported compression/encoding extension '{ext_name}' "
                                "outside this limited read-only precheck scope."
                            ),
                        }
                    )

    # Validate top-level array field types before iterating.
    top_arrays: dict[str, list[Any]] = {}
    for field_name in _TOP_LEVEL_ARRAY_FIELDS:
        if field_name in gltf:
            val = gltf[field_name]
            if not isinstance(val, list):
                errors.append(
                    {
                        "code": f"invalid_{field_name}",
                        "message": f"'{field_name}' must be a JSON array.",
                    }
                )
                top_arrays[field_name] = []
            else:
                top_arrays[field_name] = val
        else:
            top_arrays[field_name] = []

    buffers = top_arrays["buffers"]
    buffer_views = top_arrays["bufferViews"]
    accessors = top_arrays["accessors"]
    meshes = top_arrays["meshes"]
    nodes = top_arrays["nodes"]
    scenes = top_arrays["scenes"]
    images = top_arrays["images"]
    materials = top_arrays["materials"]
    textures = top_arrays["textures"]
    samplers = top_arrays["samplers"]
    skins = top_arrays["skins"]
    animations = top_arrays["animations"]
    cameras = top_arrays["cameras"]

    # Validate self-contained buffers.
    buffer_bytes_map: dict[int, bytes] = {}
    for idx, buf in enumerate(buffers):
        if not isinstance(buf, dict):
            errors.append({"code": "invalid_buffer_entry", "message": f"buffers[{idx}] must be an object."})
            continue
        _check_object_extensions(buf, f"buffers[{idx}]", errors, unsupported_errors)
        blen = buf.get("byteLength")
        if not _is_int(blen) or blen < 1:
            errors.append(
                {"code": "invalid_buffer_length", "message": f"buffers[{idx}].byteLength must be integer >= 1."}
            )
            continue
        uri = buf.get("uri")
        if uri is not None:
            if not isinstance(uri, str) or not uri.startswith("data:"):
                errors.append(
                    {
                        "code": "non_self_contained_buffer_uri",
                        "message": f"buffers[{idx}] references external URI; GLB must be self-contained.",
                    }
                )
                continue
            _, decoded = _decode_data_uri(uri)
            if decoded is None or len(decoded) < blen:
                errors.append(
                    {
                        "code": "corrupted_buffer_data_uri",
                        "message": f"buffers[{idx}] embedded data URI is invalid or shorter than byteLength.",
                    }
                )
                continue
            buffer_bytes_map[idx] = decoded[:blen]
        else:
            if idx != 0:
                errors.append(
                    {
                        "code": "invalid_bin_buffer_index",
                        "message": f"Only buffers[0] may omit 'uri' to reference GLB BIN chunk (got index {idx}).",
                    }
                )
                continue
            if bin_chunk is None:
                errors.append(
                    {
                        "code": "missing_bin_chunk",
                        "message": "buffers[0] references GLB BIN chunk, but BIN chunk is missing.",
                    }
                )
                continue
            if blen > len(bin_chunk):
                errors.append(
                    {
                        "code": "buffer_exceeds_bin_chunk",
                        "message": f"buffers[0].byteLength ({blen}) exceeds BIN chunk size ({len(bin_chunk)}).",
                    }
                )
                continue
            buffer_bytes_map[idx] = bin_chunk[:blen]

    # Validate bufferViews.
    valid_bv: dict[int, tuple[bytes, int, int, int | None, int | None]] = {}
    for idx, bv in enumerate(buffer_views):
        if not isinstance(bv, dict):
            errors.append({"code": "invalid_buffer_view", "message": f"bufferViews[{idx}] must be an object."})
            continue
        bv_has_ext = _check_object_extensions(bv, f"bufferViews[{idx}]", errors, unsupported_errors)
        buf_idx = bv.get("buffer")
        bv_offset = bv.get("byteOffset", 0)
        bv_length = bv.get("byteLength")
        bv_stride = bv.get("byteStride")
        bv_target = bv.get("target")
        if bv_target is not None:
            if not _is_int(bv_target) or bv_target not in (34962, 34963):
                errors.append(
                    {"code": "invalid_buffer_view_target", "message": f"bufferViews[{idx}].target is invalid."}
                )
                continue
        if not _is_int(buf_idx) or buf_idx not in buffer_bytes_map:
            if not bv_has_ext:
                errors.append(
                    {"code": "buffer_view_bad_buffer", "message": f"bufferViews[{idx}] references invalid buffer {buf_idx}."}
                )
            continue
        if not _is_int(bv_offset) or bv_offset < 0 or not _is_int(bv_length) or bv_length <= 0:
            errors.append(
                {"code": "buffer_view_bad_range", "message": f"bufferViews[{idx}] has invalid byteOffset/byteLength."}
            )
            continue
        buf_data = buffer_bytes_map[buf_idx]
        if bv_offset + bv_length > len(buf_data):
            errors.append(
                {
                    "code": "buffer_view_out_of_bounds",
                    "message": (
                        f"bufferViews[{idx}] range [{bv_offset}, {bv_offset + bv_length}) "
                        f"exceeds buffer {buf_idx} length {len(buf_data)}."
                    ),
                }
            )
            continue
        if bv_stride is not None:
            if not _is_int(bv_stride) or bv_stride < 4 or bv_stride > 252 or bv_stride % 4 != 0:
                errors.append(
                    {"code": "invalid_byte_stride", "message": f"bufferViews[{idx}] has invalid byteStride {bv_stride}."}
                )
                continue
        valid_bv[idx] = (buf_data, bv_offset, bv_length, bv_stride, bv_target)

    # Validate images are self-contained and embedded PNG/JPEG data passes strict chunk/CRC + pixel decode.
    valid_images: set[int] = set()
    unsupported_images: set[int] = set()
    for idx, img_def in enumerate(images):
        if not isinstance(img_def, dict):
            errors.append({"code": "invalid_image_entry", "message": f"images[{idx}] must be an object."})
            continue
        img_has_ext = _check_object_extensions(img_def, f"images[{idx}]", errors, unsupported_errors)
        if img_has_ext:
            unsupported_images.add(idx)
        raw_mime = img_def.get("mimeType")
        if raw_mime is not None and not isinstance(raw_mime, str):
            errors.append(
                {"code": "invalid_image_mime_type", "message": f"images[{idx}].mimeType must be a string."}
            )
            continue

        img_uri = img_def.get("uri")
        img_bv = img_def.get("bufferView")
        img_bytes: bytes | None = None
        effective_mime = raw_mime.strip().lower() if isinstance(raw_mime, str) else ""

        if img_uri is not None and img_bv is not None:
            errors.append(
                {"code": "image_ambiguous_source", "message": f"images[{idx}] cannot specify both uri and bufferView."}
            )
            continue

        if img_uri is not None:
            if not isinstance(img_uri, str) or not img_uri.startswith("data:"):
                errors.append(
                    {
                        "code": "non_self_contained_image_uri",
                        "message": f"images[{idx}] references external URI; GLB must be self-contained.",
                    }
                )
                continue
            uri_mime, img_bytes = _decode_data_uri(img_uri)
            if img_bytes is None:
                errors.append(
                    {"code": "corrupted_image_data_uri", "message": f"images[{idx}] has invalid data URI."}
                )
                continue
            if not effective_mime:
                effective_mime = uri_mime
        elif img_bv is not None:
            if not _is_int(img_bv) or img_bv not in valid_bv:
                errors.append(
                    {"code": "image_bad_buffer_view", "message": f"images[{idx}] references invalid bufferView {img_bv}."}
                )
                continue
            if not effective_mime:
                errors.append(
                    {"code": "image_missing_mime_type", "message": f"images[{idx}] using bufferView requires mimeType."}
                )
                continue
            bdata, boff, blen, _, _ = valid_bv[img_bv]
            img_bytes = bdata[boff : boff + blen]
        else:
            errors.append(
                {"code": "image_missing_source", "message": f"images[{idx}] must provide embedded bufferView or data URI."}
            )
            continue

        if effective_mime not in ("image/png", "image/jpeg"):
            unsupported_images.add(idx)
            unsupported_errors.append(
                {
                    "code": "unsupported_image_mime_type",
                    "message": (
                        f"images[{idx}] uses mimeType '{effective_mime or 'unspecified'}'; "
                        "read-only precheck supports embedded image/png and image/jpeg only."
                    ),
                }
            )
            continue

        assert img_bytes is not None
        ihdr_info: dict[str, Any] | None = None
        if effective_mime == "image/png":
            try:
                ihdr_info = validate_raw_png_chunks(
                    img_bytes, integrity_mode=False, allow_16bit=True
                )
            except ValidationError as exc:
                if exc.code == "animated_png_unsupported":
                    unsupported_images.add(idx)
                    unsupported_errors.append(
                        {
                            "code": "unsupported_animated_embedded_image",
                            "message": f"images[{idx}] is an animated PNG (APNG), which is unsupported.",
                        }
                    )
                else:
                    errors.append(
                        {
                            "code": "corrupted_embedded_image",
                            "message": f"images[{idx}] embedded PNG chunk/CRC validation failed: {exc.message}",
                        }
                    )
                continue
            if ihdr_info is None:
                errors.append(
                    {
                        "code": "corrupted_embedded_image",
                        "message": f"images[{idx}] declared image/png but does not have a valid PNG signature.",
                    }
                )
                continue
            if ihdr_info["width"] * ihdr_info["height"] > MAX_GLB_IMAGE_PIXELS:
                errors.append(
                    {
                        "code": "embedded_image_decompression_bomb",
                        "message": (
                            f"images[{idx}] dimensions {ihdr_info['width']}x{ihdr_info['height']} "
                            f"exceed safe precheck pixel limit ({MAX_GLB_IMAGE_PIXELS})."
                        ),
                    }
                )
                continue
        else:
            if len(img_bytes) < 4 or img_bytes[:2] != b"\xff\xd8":
                errors.append(
                    {
                        "code": "corrupted_embedded_image",
                        "message": f"images[{idx}] declared image/jpeg but lacks a valid JPEG SOI marker.",
                    }
                )
                continue

        expected_fmt = "PNG" if effective_mime == "image/png" else "JPEG"
        try:
            with Image.open(io.BytesIO(img_bytes)) as pil_img:
                if pil_img.format != expected_fmt:
                    errors.append(
                        {
                            "code": "corrupted_embedded_image",
                            "message": (
                                f"images[{idx}] declared {effective_mime} but decoded as "
                                f"{pil_img.format or 'unknown'}."
                            ),
                        }
                    )
                    continue
                w, h = pil_img.size
                if w <= 0 or h <= 0:
                    errors.append(
                        {
                            "code": "corrupted_embedded_image",
                            "message": f"images[{idx}] has invalid dimensions {w}x{h}.",
                        }
                    )
                    continue
                if ihdr_info is not None and (w != ihdr_info["width"] or h != ihdr_info["height"]):
                    errors.append(
                        {
                            "code": "corrupted_embedded_image",
                            "message": f"images[{idx}] decoded PNG dimensions do not match IHDR.",
                        }
                    )
                    continue
                if w * h > MAX_GLB_IMAGE_PIXELS:
                    errors.append(
                        {
                            "code": "embedded_image_decompression_bomb",
                            "message": (
                                f"images[{idx}] dimensions {w}x{h} exceed safe precheck pixel limit "
                                f"({MAX_GLB_IMAGE_PIXELS})."
                            ),
                        }
                    )
                    continue
                is_anim = bool(getattr(pil_img, "is_animated", False))
                n_frames = int(getattr(pil_img, "n_frames", 1))
                if effective_mime == "image/png" and (is_anim or n_frames > 1):
                    unsupported_images.add(idx)
                    unsupported_errors.append(
                        {
                            "code": "unsupported_animated_embedded_image",
                            "message": f"images[{idx}] is an animated PNG (APNG), which is unsupported.",
                        }
                    )
                    continue
                # Force actual pixel decoding & buffer materialization.
                pil_img.load()
                _ = pil_img.tobytes()
                if not img_has_ext:
                    valid_images.add(idx)
        except Image.DecompressionBombError as exc:
            errors.append(
                {
                    "code": "embedded_image_decompression_bomb",
                    "message": f"images[{idx}] embedded {effective_mime} exceeded safe decompression limit: {exc}",
                }
            )
        except (
            UnidentifiedImageError,
            OSError,
            SyntaxError,
            ValueError,
            TypeError,
            OverflowError,
            MemoryError,
            struct.error,
        ) as exc:
            errors.append(
                {
                    "code": "corrupted_embedded_image",
                    "message": f"images[{idx}] embedded {effective_mime} failed decoding: {exc}",
                }
            )

    # Validate samplers.
    valid_samplers: set[int] = set()
    for idx, sampler in enumerate(samplers):
        if not isinstance(sampler, dict):
            errors.append({"code": "invalid_sampler", "message": f"samplers[{idx}] must be an object."})
            continue
        _check_object_extensions(sampler, f"samplers[{idx}]", errors, unsupported_errors)
        s_ok = True
        if "magFilter" in sampler:
            mf = sampler["magFilter"]
            if not _is_int(mf) or mf not in _VALID_SAMPLER_MAG_FILTERS:
                errors.append(
                    {"code": "invalid_sampler_filter", "message": f"samplers[{idx}].magFilter {mf!r} is invalid."}
                )
                s_ok = False
        if "minFilter" in sampler:
            mnf = sampler["minFilter"]
            if not _is_int(mnf) or mnf not in _VALID_SAMPLER_MIN_FILTERS:
                errors.append(
                    {"code": "invalid_sampler_filter", "message": f"samplers[{idx}].minFilter {mnf!r} is invalid."}
                )
                s_ok = False
        for wrap_key in ("wrapS", "wrapT"):
            if wrap_key in sampler:
                wv = sampler[wrap_key]
                if not _is_int(wv) or wv not in _VALID_SAMPLER_WRAPS:
                    errors.append(
                        {"code": "invalid_sampler_wrap", "message": f"samplers[{idx}].{wrap_key} {wv!r} is invalid."}
                    )
                    s_ok = False
        if s_ok:
            valid_samplers.add(idx)

    # Validate textures: source image MUST exist and be valid (cannot miss image); sampler must be valid if specified.
    valid_textures: set[int] = set()
    unsupported_textures: set[int] = set()
    for idx, tex in enumerate(textures):
        if not isinstance(tex, dict):
            errors.append({"code": "invalid_texture", "message": f"textures[{idx}] must be an object."})
            continue
        tex_has_ext = _check_object_extensions(tex, f"textures[{idx}]", errors, unsupported_errors)
        tex_ok = True
        tex_unsup = tex_has_ext

        if "sampler" in tex:
            sampler_idx = tex["sampler"]
            if not _is_int(sampler_idx) or not (0 <= sampler_idx < len(samplers)):
                errors.append(
                    {
                        "code": "texture_bad_sampler",
                        "message": f"textures[{idx}].sampler references invalid sampler index {sampler_idx!r}.",
                    }
                )
                tex_ok = False
            elif sampler_idx not in valid_samplers:
                errors.append(
                    {
                        "code": "texture_bad_sampler",
                        "message": f"textures[{idx}].sampler references invalid sampler {sampler_idx}.",
                    }
                )
                tex_ok = False

        if "source" not in tex or tex["source"] is None:
            if not tex_has_ext:
                errors.append(
                    {
                        "code": "texture_missing_source",
                        "message": f"textures[{idx}] is missing required 'source' image index.",
                    }
                )
            tex_ok = False
        else:
            src_idx = tex["source"]
            if not _is_int(src_idx) or not (0 <= src_idx < len(images)):
                errors.append(
                    {
                        "code": "texture_bad_source",
                        "message": f"textures[{idx}].source references invalid image index {src_idx!r}.",
                    }
                )
                tex_ok = False
            elif src_idx in unsupported_images:
                tex_unsup = True
                tex_ok = False
            elif src_idx not in valid_images:
                errors.append(
                    {
                        "code": "texture_invalid_source_image",
                        "message": f"textures[{idx}].source references image {src_idx} which failed validation.",
                    }
                )
                tex_ok = False

        if tex_unsup:
            unsupported_textures.add(idx)
        elif tex_ok:
            valid_textures.add(idx)

    # Validate materials and all textureInfo references (index -> valid texture with valid image source).
    def _validate_texture_info(tex_info: Any, location: str) -> None:
        if not isinstance(tex_info, dict):
            errors.append(
                {"code": "invalid_material_texture_info", "message": f"{location} must be an object."}
            )
            return
        _check_object_extensions(tex_info, location, errors, unsupported_errors)
        t_idx = tex_info.get("index")
        if not _is_int(t_idx) or not (0 <= t_idx < len(textures)):
            errors.append(
                {
                    "code": "material_bad_texture_index",
                    "message": f"{location}.index references invalid texture index {t_idx!r}.",
                }
            )
        elif t_idx not in valid_textures and t_idx not in unsupported_textures:
            errors.append(
                {
                    "code": "material_texture_missing_image",
                    "message": f"{location} references textures[{t_idx}] which has no valid source image.",
                }
            )
        if "texCoord" in tex_info:
            tc = tex_info["texCoord"]
            if not _is_int(tc) or tc < 0:
                errors.append(
                    {
                        "code": "invalid_material_texcoord",
                        "message": f"{location}.texCoord must be a non-negative integer, got {tc!r}.",
                    }
                )

    for m_idx, mat in enumerate(materials):
        if not isinstance(mat, dict):
            errors.append({"code": "invalid_material", "message": f"materials[{m_idx}] must be an object."})
            continue
        _check_object_extensions(mat, f"materials[{m_idx}]", errors, unsupported_errors)
        if "pbrMetallicRoughness" in mat:
            pbr = mat["pbrMetallicRoughness"]
            if not isinstance(pbr, dict):
                errors.append(
                    {
                        "code": "invalid_material",
                        "message": f"materials[{m_idx}].pbrMetallicRoughness must be an object.",
                    }
                )
            else:
                _check_object_extensions(
                    pbr, f"materials[{m_idx}].pbrMetallicRoughness", errors, unsupported_errors
                )
                _validate_numeric_vector(
                    pbr, "baseColorFactor", 4, f"materials[{m_idx}].pbrMetallicRoughness", errors
                )
                for factor_key in ("metallicFactor", "roughnessFactor"):
                    if factor_key in pbr and not _is_finite_number(pbr[factor_key]):
                        errors.append(
                            {
                                "code": "invalid_material",
                                "message": f"materials[{m_idx}].pbrMetallicRoughness.{factor_key} must be a finite number.",
                            }
                        )
                if "baseColorTexture" in pbr:
                    _validate_texture_info(
                        pbr["baseColorTexture"],
                        f"materials[{m_idx}].pbrMetallicRoughness.baseColorTexture",
                    )
                if "metallicRoughnessTexture" in pbr:
                    _validate_texture_info(
                        pbr["metallicRoughnessTexture"],
                        f"materials[{m_idx}].pbrMetallicRoughness.metallicRoughnessTexture",
                    )
        if "normalTexture" in mat:
            nt = mat["normalTexture"]
            _validate_texture_info(nt, f"materials[{m_idx}].normalTexture")
            if isinstance(nt, dict) and "scale" in nt and not _is_finite_number(nt["scale"]):
                errors.append(
                    {"code": "invalid_material", "message": f"materials[{m_idx}].normalTexture.scale must be finite."}
                )
        if "occlusionTexture" in mat:
            ot = mat["occlusionTexture"]
            _validate_texture_info(ot, f"materials[{m_idx}].occlusionTexture")
            if isinstance(ot, dict) and "strength" in ot and not _is_finite_number(ot["strength"]):
                errors.append(
                    {"code": "invalid_material", "message": f"materials[{m_idx}].occlusionTexture.strength must be finite."}
                )
        if "emissiveTexture" in mat:
            _validate_texture_info(mat["emissiveTexture"], f"materials[{m_idx}].emissiveTexture")
        _validate_numeric_vector(mat, "emissiveFactor", 3, f"materials[{m_idx}]", errors)
        if "alphaMode" in mat:
            am = mat["alphaMode"]
            if not isinstance(am, str) or am not in _VALID_ALPHA_MODES:
                errors.append(
                    {"code": "invalid_material", "message": f"materials[{m_idx}].alphaMode {am!r} is invalid."}
                )
        if "alphaCutoff" in mat:
            ac = mat["alphaCutoff"]
            if not _is_finite_number(ac) or float(ac) < 0.0:
                errors.append(
                    {"code": "invalid_material", "message": f"materials[{m_idx}].alphaCutoff must be >= 0."}
                )
        if "doubleSided" in mat and not isinstance(mat["doubleSided"], bool):
            errors.append(
                {"code": "invalid_material", "message": f"materials[{m_idx}].doubleSided must be a boolean."}
            )

    # Validate accessors.
    valid_acc: dict[int, dict[str, Any]] = {}
    for idx, acc in enumerate(accessors):
        if not isinstance(acc, dict):
            errors.append({"code": "invalid_accessor", "message": f"accessors[{idx}] must be an object."})
            continue
        acc_has_ext = _check_object_extensions(acc, f"accessors[{idx}]", errors, unsupported_errors)
        comp_type = acc.get("componentType")
        acc_type = acc.get("type")
        count = acc.get("count")
        acc_offset = acc.get("byteOffset", 0)
        normalized = acc.get("normalized", False)

        if not _is_int(comp_type) or comp_type not in COMPONENT_SIZES:
            errors.append(
                {"code": "invalid_accessor_component_type", "message": f"accessors[{idx}] has unknown componentType {comp_type!r}."}
            )
            continue
        if not isinstance(acc_type, str) or acc_type not in TYPE_COMPONENT_COUNTS:
            errors.append(
                {"code": "invalid_accessor_type", "message": f"accessors[{idx}] has unknown type {acc_type!r}."}
            )
            continue
        if not _is_int(count) or count < 1:
            errors.append(
                {"code": "invalid_accessor_count", "message": f"accessors[{idx}].count must be integer >= 1."}
            )
            continue
        if not _is_int(acc_offset) or acc_offset < 0:
            errors.append(
                {"code": "invalid_accessor_offset", "message": f"accessors[{idx}].byteOffset must be integer >= 0."}
            )
            continue
        if not isinstance(normalized, bool):
            errors.append(
                {"code": "invalid_accessor_normalized", "message": f"accessors[{idx}].normalized must be a boolean."}
            )
            continue

        expected_comps = TYPE_COMPONENT_COUNTS[acc_type]
        comp_size = COMPONENT_SIZES[comp_type]
        if acc_offset % comp_size != 0:
            errors.append(
                {
                    "code": "accessor_unaligned_offset",
                    "message": (
                        f"accessors[{idx}].byteOffset ({acc_offset}) must be a multiple of "
                        f"component size {comp_size}."
                    ),
                }
            )
            continue

        min_valid = _validate_numeric_vector(acc, "min", expected_comps, f"accessors[{idx}]", errors)
        max_valid = _validate_numeric_vector(acc, "max", expected_comps, f"accessors[{idx}]", errors)
        decl_min: list[float] | None = None
        decl_max: list[float] | None = None
        if min_valid:
            if comp_type == 5126 and not all(_is_finite_float32_representable(v) for v in acc["min"]):
                errors.append(
                    {
                        "code": "invalid_min",
                        "message": f"accessors[{idx}].min values exceed finite float32 range.",
                    }
                )
            else:
                decl_min = [float(v) for v in acc["min"]]
        if max_valid:
            if comp_type == 5126 and not all(_is_finite_float32_representable(v) for v in acc["max"]):
                errors.append(
                    {
                        "code": "invalid_max",
                        "message": f"accessors[{idx}].max values exceed finite float32 range.",
                    }
                )
            else:
                decl_max = [float(v) for v in acc["max"]]
        if decl_min is not None and decl_max is not None:
            for c_i in range(expected_comps):
                if decl_min[c_i] > decl_max[c_i]:
                    errors.append(
                        {
                            "code": "accessor_min_exceeds_max",
                            "message": (
                                f"accessors[{idx}].min[{c_i}] ({decl_min[c_i]}) exceeds "
                                f"max[{c_i}] ({decl_max[c_i]})."
                            ),
                        }
                    )

        elem_size = _accessor_element_size(acc_type, comp_type)
        bv_idx = acc.get("bufferView")
        has_sparse = False

        # Sparse accessors are explicitly NOT decoded -> validate types/alignment, flag unsupported!
        if "sparse" in acc and acc["sparse"] is not None:
            sparse = acc["sparse"]
            if not isinstance(sparse, dict):
                errors.append(
                    {"code": "invalid_sparse_accessor", "message": f"accessors[{idx}].sparse must be an object."}
                )
                continue
            has_sparse = True
            sp_count = sparse.get("count")
            sp_idx = sparse.get("indices")
            sp_val = sparse.get("values")
            if (
                not _is_int(sp_count)
                or sp_count < 1
                or sp_count > count
                or not isinstance(sp_idx, dict)
                or not isinstance(sp_val, dict)
            ):
                errors.append(
                    {"code": "invalid_sparse_accessor", "message": f"accessors[{idx}].sparse fields are invalid."}
                )
                continue
            idx_bv = sp_idx.get("bufferView")
            idx_ct = sp_idx.get("componentType")
            idx_off = sp_idx.get("byteOffset", 0)
            val_bv = sp_val.get("bufferView")
            val_off = sp_val.get("byteOffset", 0)
            if (
                not _is_int(idx_bv)
                or idx_bv not in valid_bv
                or not _is_int(idx_ct)
                or idx_ct not in INDEX_UNPACK_FORMATS
                or not _is_int(val_bv)
                or val_bv not in valid_bv
                or not _is_int(idx_off)
                or idx_off < 0
                or not _is_int(val_off)
                or val_off < 0
            ):
                errors.append(
                    {"code": "invalid_sparse_accessor", "message": f"accessors[{idx}].sparse bufferViews are invalid."}
                )
                continue
            _, idx_size = INDEX_UNPACK_FORMATS[idx_ct]
            if (
                idx_off % idx_size != 0
                or (valid_bv[idx_bv][1] + idx_off) % idx_size != 0
                or valid_bv[idx_bv][3] is not None
            ):
                errors.append(
                    {
                        "code": "accessor_unaligned_offset",
                        "message": f"accessors[{idx}].sparse.indices offset/stride is unaligned or invalid.",
                    }
                )
                continue
            if (
                val_off % comp_size != 0
                or (valid_bv[val_bv][1] + val_off) % comp_size != 0
                or valid_bv[val_bv][3] is not None
            ):
                errors.append(
                    {
                        "code": "accessor_unaligned_offset",
                        "message": f"accessors[{idx}].sparse.values offset/stride is unaligned or invalid.",
                    }
                )
                continue
            if idx_off + sp_count * idx_size > valid_bv[idx_bv][2]:
                errors.append(
                    {"code": "sparse_indices_out_of_bounds", "message": f"accessors[{idx}].sparse.indices exceeds bufferView."}
                )
                continue
            if val_off + sp_count * elem_size > valid_bv[val_bv][2]:
                errors.append(
                    {"code": "sparse_values_out_of_bounds", "message": f"accessors[{idx}].sparse.values exceeds bufferView."}
                )
                continue
            unsupported_errors.append(
                {
                    "code": "unsupported_sparse_accessor",
                    "message": (
                        f"accessors[{idx}] uses sparse accessor encoding, which is not decoded "
                        "by this limited read-only precheck."
                    ),
                }
            )

        if bv_idx is not None:
            if not _is_int(bv_idx) or bv_idx not in valid_bv:
                errors.append(
                    {"code": "accessor_bad_buffer_view", "message": f"accessors[{idx}] references invalid bufferView {bv_idx}."}
                )
                continue
            bdata, boff, blen, bstride, btarget = valid_bv[bv_idx]
            effective_offset = boff + acc_offset
            if effective_offset % comp_size != 0:
                errors.append(
                    {
                        "code": "accessor_unaligned_offset",
                        "message": (
                            f"accessors[{idx}] effective buffer offset ({boff} + {acc_offset} = {effective_offset}) "
                            f"is not aligned to component size {comp_size}."
                        ),
                    }
                )
                continue
            stride = bstride if bstride is not None else elem_size
            if stride < elem_size:
                errors.append(
                    {
                        "code": "accessor_stride_too_small",
                        "message": f"accessors[{idx}] element size {elem_size} exceeds bufferView byteStride {stride}.",
                    }
                )
                continue
            required_span = acc_offset + (count - 1) * stride + elem_size
            if required_span > blen:
                errors.append(
                    {
                        "code": "accessor_out_of_bounds",
                        "message": f"accessors[{idx}] span {required_span} exceeds bufferView length {blen}.",
                    }
                )
                continue
            valid_acc[idx] = {
                "componentType": comp_type,
                "type": acc_type,
                "count": count,
                "normalized": normalized,
                "has_sparse": has_sparse,
                "has_extension": acc_has_ext,
                "data": bdata,
                "byteOffset": acc_offset,
                "bv_offset": boff,
                "bv_stride": bstride,
                "bv_target": btarget,
                "start": effective_offset,
                "stride": stride,
                "elem_size": elem_size,
                "min": decl_min,
                "max": decl_max,
                "has_min_field": "min" in acc,
                "has_max_field": "max" in acc,
            }
        else:
            if acc_offset != 0:
                errors.append(
                    {
                        "code": "accessor_offset_without_buffer_view",
                        "message": f"accessors[{idx}] specifies byteOffset without bufferView.",
                    }
                )
                continue
            valid_acc[idx] = {
                "componentType": comp_type,
                "type": acc_type,
                "count": count,
                "normalized": normalized,
                "has_sparse": has_sparse,
                "has_extension": acc_has_ext,
                "data": None,
                "byteOffset": 0,
                "bv_offset": 0,
                "bv_stride": None,
                "bv_target": None,
                "start": 0,
                "stride": elem_size,
                "elem_size": elem_size,
                "min": decl_min,
                "max": decl_max,
                "has_min_field": "min" in acc,
                "has_max_field": "max" in acc,
            }

    # Validate meshes, primitives, actual POSITION/indices data, finite floats, and index bounds.
    if len(meshes) == 0:
        errors.append({"code": "no_mesh_geometry", "message": "GLB must contain at least one mesh."})

    primitive_count = 0
    total_vertices = 0
    total_triangles: int | None = 0
    bbox_min = [math.inf, math.inf, math.inf]
    bbox_max = [-math.inf, -math.inf, -math.inf]
    mesh_valid_primitives: dict[int, int] = {}

    for m_idx, mesh in enumerate(meshes):
        if not isinstance(mesh, dict):
            errors.append({"code": "invalid_mesh", "message": f"meshes[{m_idx}] must be an object."})
            continue
        prims = mesh.get("primitives")
        if not isinstance(prims, list) or len(prims) == 0:
            errors.append({"code": "mesh_empty_primitives", "message": f"meshes[{m_idx}] has no primitives."})
            continue
        valid_prims_for_mesh = 0
        for p_idx, prim in enumerate(prims):
            primitive_count += 1
            if not isinstance(prim, dict):
                errors.append({"code": "invalid_primitive", "message": f"meshes[{m_idx}].primitives[{p_idx}] must be an object."})
                continue
            prim_has_ext = _check_object_extensions(
                prim, f"meshes[{m_idx}].primitives[{p_idx}]", errors, unsupported_errors
            )
            prim_unsupported_backing = prim_has_ext or has_unsupported_top_extension

            mat_ref = prim.get("material")
            if mat_ref is not None:
                if not _is_int(mat_ref) or not (0 <= mat_ref < len(materials)):
                    errors.append(
                        {"code": "primitive_bad_material", "message": f"meshes[{m_idx}].primitives[{p_idx}] references invalid material {mat_ref!r}."}
                    )

            mode = prim.get("mode", 4)
            if not _is_int(mode) or not (0 <= mode <= 6):
                errors.append({"code": "invalid_primitive_mode", "message": f"Invalid primitive mode {mode!r}."})
                continue
            attrs = prim.get("attributes")
            if not isinstance(attrs, dict) or "POSITION" not in attrs:
                errors.append(
                    {
                        "code": "primitive_missing_position",
                        "message": f"meshes[{m_idx}].primitives[{p_idx}] is missing required POSITION attribute.",
                    }
                )
                continue
            pos_idx = attrs["POSITION"]
            if not _is_int(pos_idx) or pos_idx not in valid_acc:
                errors.append(
                    {
                        "code": "invalid_position_accessor",
                        "message": f"meshes[{m_idx}].primitives[{p_idx}] POSITION accessor {pos_idx!r} is invalid.",
                    }
                )
                continue
            pos_acc = valid_acc[pos_idx]
            if pos_acc["type"] != "VEC3" or pos_acc["componentType"] != 5126 or pos_acc["normalized"]:
                errors.append(
                    {
                        "code": "position_wrong_type",
                        "message": f"POSITION accessor {pos_idx} must be unnormalized VEC3 FLOAT (5126).",
                    }
                )
                continue
            pos_count = int(pos_acc["count"])
            total_vertices += pos_count
            prim_ok = True

            # Enforce 4-byte vertex attribute alignment and bufferView target for POSITION.
            if pos_acc["data"] is not None:
                if (
                    pos_acc["byteOffset"] % 4 != 0
                    or pos_acc["start"] % 4 != 0
                    or pos_acc["stride"] % 4 != 0
                ):
                    errors.append(
                        {
                            "code": "vertex_attribute_unaligned",
                            "message": (
                                f"meshes[{m_idx}].primitives[{p_idx}] POSITION accessor {pos_idx} "
                                "must be 4-byte aligned (byteOffset, effective offset, and stride)."
                            ),
                        }
                    )
                    prim_ok = False
                if pos_acc["bv_target"] == 34963:
                    errors.append(
                        {
                            "code": "vertex_attribute_bad_buffer_view_target",
                            "message": (
                                f"meshes[{m_idx}].primitives[{p_idx}] POSITION accessor {pos_idx} "
                                "cannot use ELEMENT_ARRAY_BUFFER (34963) bufferView target."
                            ),
                        }
                    )
                    prim_ok = False

            # glTF 2.0 requires POSITION accessors to declare both min and max bounds.
            if not pos_acc["has_min_field"] or not pos_acc["has_max_field"]:
                errors.append(
                    {
                        "code": "position_missing_min_max",
                        "message": (
                            f"meshes[{m_idx}].primitives[{p_idx}] POSITION accessor {pos_idx} "
                            "must declare both 'min' and 'max' arrays of 3 finite numbers."
                        ),
                    }
                )
                prim_ok = False

            # Require actual backing buffer data for POSITION unless already marked unsupported (sparse/compression).
            if pos_acc["data"] is None:
                if not (pos_acc["has_sparse"] or pos_acc["has_extension"] or prim_unsupported_backing):
                    errors.append(
                        {
                            "code": "position_no_buffer_data",
                            "message": (
                                f"meshes[{m_idx}].primitives[{p_idx}] POSITION accessor {pos_idx} "
                                "has no backing bufferView data."
                            ),
                        }
                    )
                    prim_ok = False
            else:
                pdata = pos_acc["data"]
                pstart = pos_acc["start"]
                pstride = pos_acc["stride"]
                acc_min = [math.inf, math.inf, math.inf]
                acc_max = [-math.inf, -math.inf, -math.inf]
                all_pos_finite = True
                for v in range(pos_count):
                    x, y, z = struct.unpack_from("<3f", pdata, pstart + v * pstride)
                    if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
                        errors.append(
                            {
                                "code": "non_finite_vertex_position",
                                "message": f"meshes[{m_idx}].primitives[{p_idx}] vertex {v} contains NaN/Inf coordinate.",
                            }
                        )
                        all_pos_finite = False
                        prim_ok = False
                        break
                    if x < acc_min[0]:
                        acc_min[0] = x
                    if y < acc_min[1]:
                        acc_min[1] = y
                    if z < acc_min[2]:
                        acc_min[2] = z
                    if x > acc_max[0]:
                        acc_max[0] = x
                    if y > acc_max[1]:
                        acc_max[1] = y
                    if z > acc_max[2]:
                        acc_max[2] = z
                    if x < bbox_min[0]:
                        bbox_min[0] = x
                    if y < bbox_min[1]:
                        bbox_min[1] = y
                    if z < bbox_min[2]:
                        bbox_min[2] = z
                    if x > bbox_max[0]:
                        bbox_max[0] = x
                    if y > bbox_max[1]:
                        bbox_max[1] = y
                    if z > bbox_max[2]:
                        bbox_max[2] = z

                # Verify declared min/max against actual finite float vertex bounds for non-sparse POSITION.
                if (
                    all_pos_finite
                    and not pos_acc["has_sparse"]
                    and pos_acc["min"] is not None
                    and pos_acc["max"] is not None
                ):
                    decl_min = pos_acc["min"]
                    decl_max = pos_acc["max"]
                    for axis, axis_name in enumerate(("x", "y", "z")):
                        if not math.isclose(acc_min[axis], decl_min[axis], rel_tol=1e-5, abs_tol=1e-6):
                            errors.append(
                                {
                                    "code": "position_bounds_mismatch",
                                    "message": (
                                        f"meshes[{m_idx}].primitives[{p_idx}] POSITION accessor {pos_idx} "
                                        f"declared min.{axis_name}={decl_min[axis]} does not match actual "
                                        f"finite vertex min.{axis_name}={acc_min[axis]}."
                                    ),
                                }
                            )
                            prim_ok = False
                        if not math.isclose(acc_max[axis], decl_max[axis], rel_tol=1e-5, abs_tol=1e-6):
                            errors.append(
                                {
                                    "code": "position_bounds_mismatch",
                                    "message": (
                                        f"meshes[{m_idx}].primitives[{p_idx}] POSITION accessor {pos_idx} "
                                        f"declared max.{axis_name}={decl_max[axis]} does not match actual "
                                        f"finite vertex max.{axis_name}={acc_max[axis]}."
                                    ),
                                }
                            )
                            prim_ok = False

            # Check any other attributes point to valid, 4-byte-aligned accessors of matching count.
            for attr_name, attr_acc_idx in attrs.items():
                if attr_name == "POSITION":
                    continue
                if not _is_int(attr_acc_idx) or attr_acc_idx not in valid_acc:
                    errors.append(
                        {
                            "code": "invalid_attribute_accessor",
                            "message": f"Attribute '{attr_name}' references invalid accessor {attr_acc_idx!r}.",
                        }
                    )
                    prim_ok = False
                    continue
                attr_acc = valid_acc[attr_acc_idx]
                if attr_acc["count"] != pos_count:
                    errors.append(
                        {
                            "code": "attribute_count_mismatch",
                            "message": f"Attribute '{attr_name}' count differs from POSITION count.",
                        }
                    )
                    prim_ok = False
                if attr_acc["data"] is not None:
                    if (
                        attr_acc["byteOffset"] % 4 != 0
                        or attr_acc["start"] % 4 != 0
                        or (attr_acc["count"] > 1 and attr_acc["stride"] % 4 != 0)
                    ):
                        errors.append(
                            {
                                "code": "vertex_attribute_unaligned",
                                "message": (
                                    f"Attribute '{attr_name}' accessor {attr_acc_idx} must be 4-byte aligned."
                                ),
                            }
                        )
                        prim_ok = False
                    if attr_acc["bv_target"] == 34963:
                        errors.append(
                            {
                                "code": "vertex_attribute_bad_buffer_view_target",
                                "message": (
                                    f"Attribute '{attr_name}' accessor {attr_acc_idx} cannot use "
                                    "ELEMENT_ARRAY_BUFFER (34963) bufferView target."
                                ),
                            }
                        )
                        prim_ok = False

            # Validate morph targets if present (type-safe, no crashes).
            if "targets" in prim:
                targets = prim["targets"]
                if not isinstance(targets, list):
                    errors.append(
                        {
                            "code": "invalid_morph_targets",
                            "message": f"meshes[{m_idx}].primitives[{p_idx}].targets must be a list.",
                        }
                    )
                    prim_ok = False
                else:
                    for t_idx, target in enumerate(targets):
                        if not isinstance(target, dict):
                            errors.append(
                                {
                                    "code": "invalid_morph_target",
                                    "message": f"meshes[{m_idx}].primitives[{p_idx}].targets[{t_idx}] must be an object.",
                                }
                            )
                            prim_ok = False
                            continue
                        for t_attr, t_acc_idx in target.items():
                            if not _is_int(t_acc_idx) or t_acc_idx not in valid_acc:
                                errors.append(
                                    {
                                        "code": "invalid_morph_target_accessor",
                                        "message": f"Morph target '{t_attr}' references invalid accessor {t_acc_idx!r}.",
                                    }
                                )
                                prim_ok = False
                            elif valid_acc[t_acc_idx]["count"] != pos_count:
                                errors.append(
                                    {
                                        "code": "morph_target_count_mismatch",
                                        "message": f"Morph target '{t_attr}' count differs from POSITION count.",
                                    }
                                )
                                prim_ok = False

            # Validate indices if present.
            indices_idx = prim.get("indices")
            if indices_idx is not None:
                if not _is_int(indices_idx) or indices_idx not in valid_acc:
                    errors.append(
                        {"code": "invalid_indices_accessor", "message": f"Indices accessor {indices_idx!r} is invalid."}
                    )
                    continue
                idx_acc = valid_acc[indices_idx]
                if (
                    idx_acc["type"] != "SCALAR"
                    or idx_acc["componentType"] not in INDEX_UNPACK_FORMATS
                    or idx_acc["normalized"]
                ):
                    errors.append(
                        {
                            "code": "indices_wrong_type",
                            "message": f"Indices accessor {indices_idx} must be unnormalized SCALAR unsigned integer.",
                        }
                    )
                    continue
                if idx_acc["bv_stride"] is not None:
                    errors.append(
                        {
                            "code": "indices_byte_stride_forbidden",
                            "message": f"Indices accessor {indices_idx} bufferView must not define byteStride.",
                        }
                    )
                    prim_ok = False
                if idx_acc["bv_target"] == 34962:
                    errors.append(
                        {
                            "code": "indices_bad_buffer_view_target",
                            "message": (
                                f"Indices accessor {indices_idx} bufferView target cannot be ARRAY_BUFFER (34962)."
                            ),
                        }
                    )
                    prim_ok = False
                idx_count = int(idx_acc["count"])
                if mode == 4:
                    if idx_count < 3 or idx_count % 3 != 0:
                        errors.append(
                            {
                                "code": "invalid_triangle_index_count",
                                "message": f"TRIANGLES primitive index count {idx_count} is not a positive multiple of 3.",
                            }
                        )
                        prim_ok = False
                    elif total_triangles is not None:
                        total_triangles += idx_count // 3
                else:
                    total_triangles = None

                if idx_acc["data"] is None:
                    if not (idx_acc["has_sparse"] or idx_acc["has_extension"] or prim_unsupported_backing):
                        errors.append(
                            {
                                "code": "indices_no_buffer_data",
                                "message": (
                                    f"meshes[{m_idx}].primitives[{p_idx}] indices accessor {indices_idx} "
                                    "has no backing bufferView data."
                                ),
                            }
                        )
                        prim_ok = False
                else:
                    fmt, _ = INDEX_UNPACK_FORMATS[idx_acc["componentType"]]
                    idata = idx_acc["data"]
                    istart = idx_acc["start"]
                    istride = idx_acc["stride"]
                    for k in range(idx_count):
                        (vert_index,) = struct.unpack_from(fmt, idata, istart + k * istride)
                        if vert_index >= pos_count:
                            errors.append(
                                {
                                    "code": "index_out_of_range",
                                    "message": (
                                        f"meshes[{m_idx}].primitives[{p_idx}] index {k} value "
                                        f"{vert_index} >= POSITION vertex count {pos_count}."
                                    ),
                                }
                            )
                            prim_ok = False
                            break
            else:
                if mode == 4:
                    if pos_count < 3 or pos_count % 3 != 0:
                        errors.append(
                            {
                                "code": "invalid_non_indexed_triangle_count",
                                "message": f"Non-indexed TRIANGLES primitive vertex count {pos_count} is not a positive multiple of 3.",
                            }
                        )
                        prim_ok = False
                    elif total_triangles is not None:
                        total_triangles += pos_count // 3
                else:
                    total_triangles = None

            if prim_ok:
                valid_prims_for_mesh += 1

        mesh_valid_primitives[m_idx] = valid_prims_for_mesh

    # Validate node hierarchy and transforms (iterative — no recursion limits).
    skin_count = len(skins)
    camera_count = len(cameras)
    parent_count: dict[int, int] = {}
    children_map: dict[int, list[int]] = {}
    node_mesh_map: dict[int, int] = {}

    for n_idx, node in enumerate(nodes):
        if not isinstance(node, dict):
            errors.append({"code": "invalid_node", "message": f"nodes[{n_idx}] must be an object."})
            continue
        _validate_numeric_vector(node, "matrix", 16, f"nodes[{n_idx}]", errors)
        _validate_numeric_vector(node, "translation", 3, f"nodes[{n_idx}]", errors)
        _validate_numeric_vector(node, "rotation", 4, f"nodes[{n_idx}]", errors)
        _validate_numeric_vector(node, "scale", 3, f"nodes[{n_idx}]", errors)
        if "matrix" in node and any(k in node for k in ("translation", "rotation", "scale")):
            errors.append(
                {
                    "code": "node_matrix_and_trs",
                    "message": f"nodes[{n_idx}] cannot specify both matrix and translation/rotation/scale.",
                }
            )

        mesh_ref = node.get("mesh")
        if mesh_ref is not None:
            if not _is_int(mesh_ref) or not (0 <= mesh_ref < len(meshes)):
                errors.append({"code": "node_bad_mesh", "message": f"nodes[{n_idx}] references invalid mesh {mesh_ref!r}."})
            else:
                node_mesh_map[n_idx] = mesh_ref

        skin_ref = node.get("skin")
        if skin_ref is not None:
            if not _is_int(skin_ref) or not (0 <= skin_ref < skin_count):
                errors.append({"code": "node_bad_skin", "message": f"nodes[{n_idx}] references invalid skin {skin_ref!r}."})

        cam_ref = node.get("camera")
        if cam_ref is not None:
            if not _is_int(cam_ref) or not (0 <= cam_ref < camera_count):
                errors.append({"code": "node_bad_camera", "message": f"nodes[{n_idx}] references invalid camera {cam_ref!r}."})

        kids = node.get("children", [])
        if not isinstance(kids, list):
            errors.append({"code": "node_bad_children", "message": f"nodes[{n_idx}].children must be a list."})
            continue
        valid_kids: list[int] = []
        for child_idx in kids:
            if not _is_int(child_idx) or not (0 <= child_idx < len(nodes)):
                errors.append({"code": "node_bad_child_index", "message": f"nodes[{n_idx}] references invalid child {child_idx!r}."})
                continue
            parent_count[child_idx] = parent_count.get(child_idx, 0) + 1
            if parent_count[child_idx] > 1:
                errors.append({"code": "node_multiple_parents", "message": f"nodes[{child_idx}] has multiple parents."})
            valid_kids.append(child_idx)
        children_map[n_idx] = valid_kids

    # Iterative 3-color cycle detection across node graph (safe for arbitrarily deep trees).
    visit_state: dict[int, int] = {}  # 0 = unvisited, 1 = visiting, 2 = done
    cycle_found = False
    for start_node in range(len(nodes)):
        if visit_state.get(start_node, 0) != 0:
            continue
        stack: list[tuple[int, int]] = [(start_node, 0)]
        visit_state[start_node] = 1
        while stack:
            node_i, child_pos = stack[-1]
            kids = children_map.get(node_i, [])
            if child_pos < len(kids):
                stack[-1] = (node_i, child_pos + 1)
                nxt = kids[child_pos]
                st = visit_state.get(nxt, 0)
                if st == 1:
                    cycle_found = True
                    break
                if st == 0:
                    visit_state[nxt] = 1
                    stack.append((nxt, 0))
            else:
                visit_state[node_i] = 2
                stack.pop()
        if cycle_found:
            errors.append({"code": "node_hierarchy_cycle", "message": "Cyclic node hierarchy detected."})
            break

    # Validate scenes and active mesh instances reachable from default active scene.
    for s_idx, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            errors.append({"code": "invalid_scene", "message": f"scenes[{s_idx}] must be an object."})
            continue
        snodes = scene.get("nodes", [])
        if not isinstance(snodes, list):
            errors.append({"code": "invalid_scene_nodes", "message": f"scenes[{s_idx}].nodes must be a list."})
            continue
        for ni in snodes:
            if not _is_int(ni) or not (0 <= ni < len(nodes)):
                errors.append({"code": "scene_bad_node", "message": f"scenes[{s_idx}] references invalid node {ni!r}."})

    default_scene = gltf.get("scene")
    default_scene_valid = False
    if default_scene is not None:
        if not _is_int(default_scene) or not (0 <= default_scene < len(scenes)):
            errors.append({"code": "invalid_default_scene", "message": f"Default scene index {default_scene!r} is out of bounds."})
        else:
            default_scene_valid = True

    active_mesh_instances = 0
    if len(scenes) == 0:
        errors.append(
            {
                "code": "no_active_mesh_instance",
                "message": "GLB has no scenes; active mesh instance cannot be verified.",
            }
        )
    elif default_scene is None:
        errors.append(
            {
                "code": "no_active_mesh_instance",
                "message": "GLB omits default active 'scene' index; active mesh instance cannot be verified.",
            }
        )
    elif default_scene_valid and isinstance(scenes[default_scene], dict):
        root_nodes = scenes[default_scene].get("nodes", [])
        if isinstance(root_nodes, list):
            active_visited: set[int] = set()
            traversal_stack: list[int] = [
                ni for ni in root_nodes if _is_int(ni) and 0 <= ni < len(nodes)
            ]
            while traversal_stack:
                cur = traversal_stack.pop()
                if cur in active_visited:
                    continue
                active_visited.add(cur)
                mref = node_mesh_map.get(cur)
                if mref is not None and mesh_valid_primitives.get(mref, 0) > 0:
                    active_mesh_instances += 1
                for child_i in children_map.get(cur, []):
                    if child_i not in active_visited:
                        traversal_stack.append(child_i)
        if active_mesh_instances == 0:
            errors.append(
                {
                    "code": "no_active_mesh_instance",
                    "message": (
                        f"Active scene {default_scene} contains no reachable node referencing "
                        "a mesh with valid geometry."
                    ),
                }
            )

    if errors:
        return _fail(
            errors + unsupported_errors,
            file_sha256=file_sha,
            byte_length=byte_length,
            structure_status="corrupted",
            art_approval_status="blocked_corrupted_glb",
        )

    if unsupported_errors:
        return _fail(
            unsupported_errors,
            file_sha256=file_sha,
            byte_length=byte_length,
            structure_status="unsupported",
            art_approval_status="blocked_unsupported_glb",
        )

    bbox = (
        {
            "min": [round(v, 6) for v in bbox_min],
            "max": [round(v, 6) for v in bbox_max],
        }
        if math.isfinite(bbox_min[0])
        else None
    )

    summary: dict[str, Any] = {
        "gltf_version": asset["version"],
        "is_self_contained": True,
        "has_bin_chunk": bin_chunk is not None,
        "bin_chunk_bytes": len(bin_chunk) if bin_chunk is not None else 0,
        "scene_count": len(scenes),
        "node_count": len(nodes),
        "mesh_count": len(meshes),
        "active_mesh_instance_count": active_mesh_instances,
        "primitive_count": primitive_count,
        "vertex_count": total_vertices,
        "triangle_count": total_triangles,
        "material_count": len(materials),
        "texture_count": len(textures),
        "image_count": len(images),
        "skin_count": skin_count,
        "animation_count": len(animations),
        "bounding_box": bbox,
    }

    return GlbInspectionResult(
        valid=True,
        structure_status="valid_structure",
        art_approval_status="not_evaluated_requires_render_blind_review",
        file_sha256=file_sha,
        byte_length=byte_length,
        errors=[],
        summary=summary,
        unverified_items=list(UNVERIFIED_3D_ITEMS),
    )
