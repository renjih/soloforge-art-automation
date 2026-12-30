"""Dual blind review material separation, receipt verification, evidence checks, and adjudication."""

from __future__ import annotations

import contextlib
import json
import re
import secrets
import sqlite3
import unicodedata
from pathlib import Path
from typing import Any

from sfart import ISOLATION_CLAIM, __version__
from sfart.db import WorkspaceStore, canonical_json, new_id, sha256_bytes, sha256_json, utc_now
from sfart.errors import IntegrityError, StateError, ValidationError
from sfart.fs import ExclusiveEmptyDirClaim
from sfart.imaging import (
    ProtectedRegionReport,
    inspect_png,
    inspect_png_bytes,
    read_and_inspect_png,
    render_stripped_png_bytes,
)

VALID_SEATS = ("A", "B")
VALID_VERDICTS = ("approve", "reject", "uncertain")

DEFAULT_NEUTRAL_QUESTIONS = [
    "Does the image read clearly at normal viewing size without unintended artifacts?",
    "Are edges, silhouettes, surface details, and key focal marks clean and consistent?",
    "List concrete visual observations supporting your verdict.",
]

# Exact normalized placeholder strings that do not constitute substantive evidence.
_RUBBER_STAMP_TOKENS = frozenset(
    {
        "",
        "ok",
        "okay",
        "lgtm",
        "pass",
        "passed",
        "approve",
        "approved",
        "reject",
        "rejected",
        "yes",
        "no",
        "good",
        "fine",
        "nice",
        "looks good",
        "looks fine",
        "looks ok",
        "none",
        "n/a",
        "na",
        "nil",
        "null",
        "tbd",
        "todo",
        "nothing",
        "empty",
        "skipped",
        "skip",
        "无",
        "没有",
        "暂无",
        "通过",
        "合格",
        "可以",
        "行",
        "好",
        "很好",
        "不错",
        "没问题",
        "待定",
        "拒绝",
        "驳回",
        "不通过",
        "不合格",
        "不行",
        "略",
        "跳过",
        "暂缺",
        "空缺",
        "空白",
    }
)

# Exact whole-line explicit denials of evidence (English and Chinese).
_EXPLICIT_EVIDENCE_DENIALS = frozenset(
    {
        "no evidence",
        "no evidence provided",
        "no evidence available",
        "no evidence given",
        "no evidence found",
        "no evidence supplied",
        "no evidence yet",
        "no visual evidence",
        "no concrete evidence",
        "no supporting evidence",
        "none provided",
        "not provided",
        "not available",
        "not applicable",
        "without evidence",
        "missing evidence",
        "lack of evidence",
        "lacks evidence",
        "no proof",
        "no basis",
        "no justification",
        "no reason",
        "no reason given",
        "no reason provided",
        "no comment",
        "no comments",
        "no observation",
        "no observations",
        "no details",
        "no details provided",
        "nothing to report",
        "nothing provided",
        "i have no evidence",
        "there is no evidence",
        "did not check",
        "didn't check",
        "not checked",
        "unchecked",
        "没有证据",
        "无证据",
        "暂无证据",
        "缺少证据",
        "缺乏证据",
        "缺证据",
        "未提供证据",
        "没有提供证据",
        "没提供证据",
        "不提供证据",
        "未给证据",
        "未附证据",
        "没有依据",
        "无依据",
        "缺乏依据",
        "未提供依据",
        "没有理由",
        "无理由",
        "没有说明",
        "无说明",
        "未说明",
        "没有观察",
        "无观察",
        "未检查",
        "没检查",
        "未核查",
        "没看",
        "未看",
        "无内容",
        "没有内容",
        "无任何证据",
        "没有任何证据",
        "未提供任何证据",
        "没有提供任何证据",
        "没提供任何证据",
    }
)

# Anchored whole-line fallback patterns for explicit evidence denials only.
# Deliberately does NOT match substantive observations like "No evidence of pixel bleeding on handle."
_EN_DENIAL_PATTERNS = (
    re.compile(
        r"^(?:there\s+(?:is|are)\s+|i\s+have\s+|we\s+have\s+)?"
        r"(?:no|zero|without(?:\s+any)?|lacking|lack\s+of|missing)\s+"
        r"(?:(?:any|concrete|visual|supporting|valid|real|further|additional|specific|actual)\s+)*"
        r"(?:evidence|proof|basis|justification|observations?|details?|reasons?)"
        r"(?:\s+(?:is|are|was|were))?"
        r"(?:\s+(?:provided|given|available|supplied|found|included|attached|recorded|submitted|present|yet|here|at\s+all))*$"
    ),
    re.compile(
        r"^(?:(?:visual|supporting|concrete)\s+)?(?:evidence|proof|observations?|details?|reasons?)"
        r"(?:\s*[:=-]\s*|\s+(?:is|are|was|were)\s+|\s+)"
        r"(?:none|n/?a|nil|null|empty|missing|absent|unavailable|omitted|skipped|tbd|todo|"
        r"not\s+(?:provided|given|available|supplied|applicable|included|recorded|submitted|found))$"
    ),
    re.compile(
        r"^(?:(?:did|do|does|could)\s+not|didn't|don't|cannot|can't)\s+"
        r"(?:provide|give|have|find|include|supply|check|inspect|review)\s*"
        r"(?:(?:any|concrete|visual|supporting|valid)\s+)*"
        r"(?:evidence|proof|observations?|details?|reasons?|it|this|image)?$"
    ),
)

_ZH_DENIAL_PATTERNS = (
    re.compile(
        r"^(?:目前|暂时|当前|现在|此处|这里|本人|我)?\s*"
        r"(?:没有|没|无|暂无|未|不|缺少|缺乏|缺)"
        r"(?:有|提供|给出|给|附带|附|填写|填|找到|发现|看到|记录|提交)?"
        r"(?:任何|具体|有效|视觉|实质|实质性|充分|相关|明确|更多|额外)*"
        r"(?:证据|依据|佐证|凭据|证明|理由|观察|细节|说明|内容)"
        r"(?:可提供|可用|可填|缺失|为空|不足)?$"
    ),
    re.compile(
        r"^(?:视觉|具体|有效|实质)?(?:证据|依据|佐证|理由|观察|说明)"
        r"(?:\s*[:：=-]\s*|\s*)"
        r"(?:无|没有|暂无|缺失|缺|缺少|空|空白|为空|暂缺|略|未提供|没有提供|没提供|不提供|未填写|none|n/?a|null)$"
    ),
)

_STRIP_EDGE_CHARS = " \t\r\n.,!?;:-_~()[]{}<>\"'`。，！？；：—…（）【】《》“”‘’"


def _is_non_substantive_evidence_line(normalized: str) -> bool:
    """Return True if a normalized whole evidence line is a placeholder or explicit denial."""
    if normalized in _RUBBER_STAMP_TOKENS or normalized in _EXPLICIT_EVIDENCE_DENIALS:
        return True
    for pat in _EN_DENIAL_PATTERNS:
        if pat.match(normalized):
            return True
    for pat in _ZH_DENIAL_PATTERNS:
        if pat.match(normalized):
            return True
    return False


def _has_cjk(text: str) -> bool:
    for ch in text:
        cp = ord(ch)
        if (
            0x4E00 <= cp <= 0x9FFF
            or 0x3400 <= cp <= 0x4DBF
            or 0x3040 <= cp <= 0x30FF
            or 0xAC00 <= cp <= 0xD7AF
        ):
            return True
    return False


def _meaningful_char_count(text: str) -> int:
    count = 0
    for ch in text:
        cat = unicodedata.category(ch)
        if cat.startswith(("L", "N")):
            count += 1
    return count


def evaluate_evidence(evidence: Any) -> tuple[bool, str, list[str]]:
    """Validate structured review evidence list.

    Returns `(sufficient, issue_code, cleaned_items)`.
    Uses structured list validation and exact-line placeholder filtering rather than
    naive substring checks so substantive observations containing words like "okay"
    or "pass" are accepted while empty/rubber-stamp entries are flagged as missing.
    """
    if not isinstance(evidence, list):
        raise ValidationError(
            "invalid_evidence_format",
            "Review field 'evidence' must be a JSON list of observation strings.",
        )
    cleaned: list[str] = []
    substantive_count = 0
    for idx, item in enumerate(evidence):
        if not isinstance(item, str):
            raise ValidationError(
                "invalid_evidence_item",
                f"Evidence item at index {idx} must be a string.",
            )
        stripped = item.strip()
        if not stripped:
            continue
        cleaned.append(stripped)
        normalized = " ".join(stripped.strip(_STRIP_EDGE_CHARS).lower().split())
        if _is_non_substantive_evidence_line(normalized):
            continue
        meaningful = _meaningful_char_count(normalized)
        if _has_cjk(normalized):
            if meaningful >= 4:
                substantive_count += 1
        else:
            if meaningful >= 8:
                substantive_count += 1

    if not cleaned:
        return False, "missing_evidence_empty", cleaned
    if substantive_count == 0:
        return False, "missing_evidence_insufficient", cleaned
    return True, "", cleaned


def ensure_empty_output_dir(
    out_dir: Path, label: str = "output directory", *, create: bool = True
) -> None:
    """Verify out_dir is not a symlink and either does not exist or is completely empty."""
    if out_dir.is_symlink():
        raise ValidationError(
            "output_is_symlink",
            f"Refusing to write into symlink {label}: {out_dir.name}",
        )
    if out_dir.exists():
        if not out_dir.is_dir():
            raise ValidationError(
                "output_path_not_dir",
                f"Expected {label} to be a directory, got existing file: {out_dir.name}",
            )
        if any(out_dir.iterdir()):
            raise ValidationError(
                "output_dir_not_empty",
                f"Refusing to write into non-empty {label}: {out_dir.name}",
            )
    elif create:
        out_dir.mkdir(parents=True, exist_ok=True)


def _encode_json_bytes(payload: dict[str, Any]) -> bytes:
    return (json.dumps(payload, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _seat_a_instructions(scope: str) -> str:
    return (
        "# Blind Review Packet — Seat A (Material Separation Only)\n\n"
        "- **Scope**: `" + scope + "`\n"
        "- **Isolation Notice**: This tool provides **material separation only** "
        "(metadata-stripped image + independent neutral questions). It does **not** verify "
        "reviewer identity and does not claim cognitive, network, or hardware isolation.\n"
        "- **What you have**: `subject.png` (metadata stripped), `packet.json`, "
        "`response_template.json`.\n"
        "- **How to review**:\n"
        "  1. Inspect `subject.png` independently against the neutral questions in `packet.json`.\n"
        "  2. Copy `response_template.json` and fill in `verdict` (`approve`, `reject`, or `uncertain`), "
        "concrete `evidence` strings, `summary`, and optional `issues`.\n"
        "  3. Do NOT modify `scope`, `seat`, `receipt_code`, `packet_sha256`, or `subject_rgba_sha256`, "
        "and do NOT alter `packet.json` or `subject.png` in this folder.\n"
        "  4. Submit your completed JSON report back to `sfart`.\n"
    )


def _seat_b_instructions(scope: str) -> str:
    return (
        "# Blind Review Packet — Seat B (Material Separation Only)\n\n"
        "- **Scope**: `" + scope + "`\n"
        "- **Isolation Notice**: This tool provides **material separation only** "
        "(metadata-stripped subject + anonymous reference/neutral requirements). It does **not** "
        "verify reviewer identity and does not claim cognitive, network, or hardware isolation.\n"
        "- **What you have**: `subject.png` (metadata stripped), optional `reference_*.png` "
        "(metadata stripped), `packet.json` (with confirmed neutral requirements), "
        "`response_template.json`.\n"
        "- **How to review**:\n"
        "  1. Inspect `subject.png` against the provided reference image(s) and/or neutral requirements.\n"
        "  2. Copy `response_template.json` and fill in `verdict` (`approve`, `reject`, or `uncertain`), "
        "concrete `evidence` strings, `summary`, and optional `issues`.\n"
        "  3. Do NOT modify `scope`, `seat`, `receipt_code`, `packet_sha256`, or `subject_rgba_sha256`, "
        "and do NOT alter `packet.json`, `subject.png`, or `reference_*.png` in this folder.\n"
        "  4. Submit your completed JSON report back to `sfart`.\n"
    )


def export_blind_packets_in_tx(
    store: WorkspaceStore,
    conn: sqlite3.Connection,
    *,
    scope: str,
    task_id: str,
    target_id: str,
    target_blob_relpath: str,
    target_file_sha256: str,
    target_rgba_sha256: str,
    out_dir: Path,
    neutral_questions: list[str],
    reference_blobs: list[dict[str, Any]],
    neutral_requirements: list[str],
    reissue: bool = False,
    claim_stack: contextlib.ExitStack | None = None,
) -> dict[str, Any]:
    """Export Seat A and/or Seat B anonymous review packets inside an open transaction.

    When `reissue=True`, ONLY unsubmitted active seats are expired and reissued.
    Submitted seats remain permanently valid with idempotent receipt replay intact;
    reissuing is refused outright once both seats have submitted.

    When `claim_stack` is provided, the ExclusiveEmptyDirClaim is registered on
    that stack and returned under `_dir_claim` so the caller commits the claim
    ONLY after the SQLite transaction commits.
    """
    open_rows = conn.execute(
        """
        SELECT packet_id, seat, status, export_batch
        FROM review_packets
        WHERE scope = ? AND target_id = ? AND status IN ('active', 'submitted')
        """,
        (scope, target_id),
    ).fetchall()
    sub_rows = conn.execute(
        """
        SELECT DISTINCT seat
        FROM review_submissions
        WHERE scope = ? AND target_id = ?
        """,
        (scope, target_id),
    ).fetchall()

    submitted_seats = {row["seat"] for row in open_rows if row["status"] == "submitted"} | {
        row["seat"] for row in sub_rows
    }
    active_seats = {row["seat"] for row in open_rows if row["status"] == "active"} - submitted_seats

    if open_rows and not reissue:
        raise StateError(
            "packets_already_exported",
            (
                "Active or submitted review packets already exist for this round. "
                "Use existing packets to resume, or pass --reissue to replace only unsubmitted seat packet(s)."
            ),
            {
                "open_seats": sorted(row["seat"] for row in open_rows),
                "submitted_seats": sorted(submitted_seats),
                "active_seats": sorted(active_seats),
            },
        )

    seats_to_export = [seat for seat in VALID_SEATS if seat not in submitted_seats]
    if not seats_to_export:
        raise StateError(
            "all_seats_already_submitted",
            (
                "Both Seat A and Seat B have already submitted reviews for this round; "
                "submitted votes are permanent and cannot be reissued. "
                "Run adjudication or register a revised round instead."
            ),
            {"submitted_seats": sorted(submitted_seats)},
        )

    # Claim and lock the target output directory exclusively before writing any packet files.
    local_stack: contextlib.ExitStack | None = None
    if claim_stack is None:
        local_stack = contextlib.ExitStack()
        active_stack = local_stack
    else:
        active_stack = claim_stack

    try:
        claim = active_stack.enter_context(
            ExclusiveEmptyDirClaim(out_dir, label="review packet directory")
        )

        # Verify target blob integrity before exporting.
        target_blob_path = store.verify_blob(target_blob_relpath, target_file_sha256)
        target_digest = inspect_png(target_blob_path)
        if target_digest.rgba_sha256 != target_rgba_sha256:
            raise IntegrityError(
                "target_rgba_mismatch",
                "Stored target image RGBA digest does not match recorded digest.",
            )

        # Verify reference blobs only when Seat B will be exported.
        verified_refs: list[tuple[Path, dict[str, Any]]] = []
        if "B" in seats_to_export:
            for ref in reference_blobs:
                ref_path = store.verify_blob(ref["relpath"], ref["file_sha256"])
                ref_digest = inspect_png(ref_path)
                if ref_digest.rgba_sha256 != ref["rgba_sha256"]:
                    raise IntegrityError(
                        "reference_rgba_mismatch",
                        "Stored reference image RGBA digest does not match recorded digest.",
                    )
                verified_refs.append((ref_path, ref))

        max_batch_row = conn.execute(
            "SELECT COALESCE(MAX(export_batch), 0) AS max_batch FROM review_packets WHERE scope = ? AND target_id = ?",
            (scope, target_id),
        ).fetchone()
        next_batch = int(max_batch_row["max_batch"]) + 1

        if open_rows and reissue:
            for seat in seats_to_export:
                conn.execute(
                    """
                    UPDATE review_packets
                    SET status = 'expired'
                    WHERE scope = ? AND target_id = ? AND seat = ? AND status = 'active'
                    """,
                    (scope, target_id, seat),
                )

        questions = list(neutral_questions) if neutral_questions else list(DEFAULT_NEUTRAL_QUESTIONS)
        now = utc_now()

        # Re-verify directory is still empty immediately before writing files.
        claim.verify_still_empty()

        # Render stripped PNG bytes once from verified blobs before writing exclusively.
        subj_png_bytes, subj_expected_digest = render_stripped_png_bytes(target_blob_path)
        if subj_expected_digest.rgba_sha256 != target_rgba_sha256:
            raise IntegrityError(
                "target_rgba_mismatch",
                "Stripped target image RGBA digest does not match recorded digest.",
            )

        seats_payload: dict[str, dict[str, Any]] = {}
        packets_to_insert: list[tuple[str, str, str, str, str, str]] = []

        if "A" in seats_to_export:
            seat_a_dir = claim.create_subdir("seat_a")
            claim.write_bytes_exclusive("subject.png", subj_png_bytes, subdir="seat_a")
            subj_a_digest = inspect_png_bytes(
                claim.read_bytes_nofollow("subject.png", subdir="seat_a"),
                label="subject.png",
            )
            if (
                subj_a_digest.file_sha256 != subj_expected_digest.file_sha256
                or subj_a_digest.rgba_sha256 != target_rgba_sha256
            ):
                raise IntegrityError(
                    "metadata_strip_pixel_mismatch",
                    "Exported Seat A subject.png verification mismatch.",
                )
            receipt_a = f"SFART-A-{secrets.token_hex(12)}"
            packet_a_body: dict[str, Any] = {
                "schema_version": __version__,
                "isolation_claim": ISOLATION_CLAIM,
                "isolation_notice": (
                    "Material separation only: Seat A sees only a metadata-stripped anonymous image "
                    "and neutral questions. Does not verify reviewer identity or claim cognitive/network/hardware isolation."
                ),
                "scope": scope,
                "seat": "A",
                "receipt_code": receipt_a,
                "subject_image": "subject.png",
                "subject_file_sha256": subj_a_digest.file_sha256,
                "subject_rgba_sha256": subj_a_digest.rgba_sha256,
                "subject_dimensions": [subj_a_digest.width, subj_a_digest.height],
                "neutral_questions": questions,
            }
            packet_a_sha = sha256_json(
                {
                    "task_id": task_id,
                    "target_id": target_id,
                    "target_file_sha256": target_file_sha256,
                    "export_batch": next_batch,
                    "packet": packet_a_body,
                }
            )
            packet_a_payload = dict(packet_a_body, packet_sha256=packet_a_sha)
            packet_a_bytes = _encode_json_bytes(packet_a_payload)
            claim.write_bytes_exclusive("packet.json", packet_a_bytes, subdir="seat_a")
            claim.write_bytes_exclusive(
                "response_template.json",
                _encode_json_bytes(
                    {
                        "scope": scope,
                        "seat": "A",
                        "receipt_code": receipt_a,
                        "packet_sha256": packet_a_sha,
                        "subject_rgba_sha256": subj_a_digest.rgba_sha256,
                        "verdict": "",
                        "evidence": [],
                        "summary": "",
                        "issues": [],
                        "reviewer_label": "",
                    }
                ),
                subdir="seat_a",
            )
            claim.write_text_exclusive(
                "REVIEW_INSTRUCTIONS.md",
                _seat_a_instructions(scope),
                subdir="seat_a",
            )
            seat_a_manifest = canonical_json(
                {
                    "packet_file_sha256": sha256_bytes(packet_a_bytes),
                    "packet_json_sha256": sha256_json(packet_a_payload),
                    "subject": {
                        "filename": "subject.png",
                        "file_sha256": subj_a_digest.file_sha256,
                        "rgba_sha256": subj_a_digest.rgba_sha256,
                        "dimensions": [subj_a_digest.width, subj_a_digest.height],
                    },
                    "reference_images": [],
                }
            )
            packet_a_id = new_id("pkt")
            packets_to_insert.append(
                (
                    packet_a_id,
                    "A",
                    receipt_a,
                    packet_a_sha,
                    str(seat_a_dir.resolve()),
                    seat_a_manifest,
                )
            )
            seats_payload["A"] = {
                "packet_id": packet_a_id,
                "receipt_code": receipt_a,
                "packet_sha256": packet_a_sha,
                "subject_rgba_sha256": subj_a_digest.rgba_sha256,
                "relative_dir": "seat_a",
            }

        if "B" in seats_to_export:
            seat_b_dir = claim.create_subdir("seat_b")
            claim.write_bytes_exclusive("subject.png", subj_png_bytes, subdir="seat_b")
            subj_b_digest = inspect_png_bytes(
                claim.read_bytes_nofollow("subject.png", subdir="seat_b"),
                label="subject.png",
            )
            if (
                subj_b_digest.file_sha256 != subj_expected_digest.file_sha256
                or subj_b_digest.rgba_sha256 != target_rgba_sha256
            ):
                raise IntegrityError(
                    "metadata_strip_pixel_mismatch",
                    "Exported Seat B subject.png verification mismatch.",
                )
            exported_refs: list[dict[str, Any]] = []
            for idx, (ref_path, ref_meta) in enumerate(verified_refs, start=1):
                ref_filename = f"reference_{idx:02d}.png"
                ref_png_bytes, ref_expected_digest = render_stripped_png_bytes(ref_path)
                claim.write_bytes_exclusive(ref_filename, ref_png_bytes, subdir="seat_b")
                ref_out_digest = inspect_png_bytes(
                    claim.read_bytes_nofollow(ref_filename, subdir="seat_b"),
                    label=ref_filename,
                )
                if (
                    ref_out_digest.file_sha256 != ref_expected_digest.file_sha256
                    or ref_out_digest.rgba_sha256 != ref_meta["rgba_sha256"]
                ):
                    raise IntegrityError(
                        "metadata_strip_pixel_mismatch",
                        f"Exported Seat B {ref_filename} verification mismatch.",
                    )
                exported_refs.append(
                    {
                        "filename": ref_filename,
                        "file_sha256": ref_out_digest.file_sha256,
                        "rgba_sha256": ref_out_digest.rgba_sha256,
                        "dimensions": [ref_out_digest.width, ref_out_digest.height],
                    }
                )
            receipt_b = f"SFART-B-{secrets.token_hex(12)}"
            packet_b_body: dict[str, Any] = {
                "schema_version": __version__,
                "isolation_claim": ISOLATION_CLAIM,
                "isolation_notice": (
                    "Material separation only: Seat B sees a metadata-stripped anonymous image plus "
                    "anonymous reference image(s) and/or confirmed neutral requirements. "
                    "Does not verify reviewer identity or claim cognitive/network/hardware isolation."
                ),
                "scope": scope,
                "seat": "B",
                "receipt_code": receipt_b,
                "subject_image": "subject.png",
                "subject_file_sha256": subj_b_digest.file_sha256,
                "subject_rgba_sha256": subj_b_digest.rgba_sha256,
                "subject_dimensions": [subj_b_digest.width, subj_b_digest.height],
                "reference_images": exported_refs,
                "neutral_requirements": list(neutral_requirements),
                "neutral_questions": questions,
            }
            packet_b_sha = sha256_json(
                {
                    "task_id": task_id,
                    "target_id": target_id,
                    "target_file_sha256": target_file_sha256,
                    "export_batch": next_batch,
                    "packet": packet_b_body,
                }
            )
            packet_b_payload = dict(packet_b_body, packet_sha256=packet_b_sha)
            packet_b_bytes = _encode_json_bytes(packet_b_payload)
            claim.write_bytes_exclusive("packet.json", packet_b_bytes, subdir="seat_b")
            claim.write_bytes_exclusive(
                "response_template.json",
                _encode_json_bytes(
                    {
                        "scope": scope,
                        "seat": "B",
                        "receipt_code": receipt_b,
                        "packet_sha256": packet_b_sha,
                        "subject_rgba_sha256": subj_b_digest.rgba_sha256,
                        "verdict": "",
                        "evidence": [],
                        "summary": "",
                        "issues": [],
                        "reviewer_label": "",
                    }
                ),
                subdir="seat_b",
            )
            claim.write_text_exclusive(
                "REVIEW_INSTRUCTIONS.md",
                _seat_b_instructions(scope),
                subdir="seat_b",
            )
            seat_b_manifest = canonical_json(
                {
                    "packet_file_sha256": sha256_bytes(packet_b_bytes),
                    "packet_json_sha256": sha256_json(packet_b_payload),
                    "subject": {
                        "filename": "subject.png",
                        "file_sha256": subj_b_digest.file_sha256,
                        "rgba_sha256": subj_b_digest.rgba_sha256,
                        "dimensions": [subj_b_digest.width, subj_b_digest.height],
                    },
                    "reference_images": exported_refs,
                }
            )
            packet_b_id = new_id("pkt")
            packets_to_insert.append(
                (
                    packet_b_id,
                    "B",
                    receipt_b,
                    packet_b_sha,
                    str(seat_b_dir.resolve()),
                    seat_b_manifest,
                )
            )
            seats_payload["B"] = {
                "packet_id": packet_b_id,
                "receipt_code": receipt_b,
                "packet_sha256": packet_b_sha,
                "subject_rgba_sha256": subj_b_digest.rgba_sha256,
                "reference_count": len(exported_refs),
                "requirement_count": len(neutral_requirements),
                "relative_dir": "seat_b",
            }

        for pid, seat, receipt, psha, seat_dir_str, manifest_json in packets_to_insert:
            conn.execute(
                """
                INSERT INTO review_packets (
                    packet_id, scope, task_id, target_id,
                    target_file_sha256, target_rgba_sha256,
                    seat, receipt_code, packet_sha256,
                    export_batch, status,
                    exported_seat_dir, exported_manifest_json,
                    created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, ?, ?)
                """,
                (
                    pid,
                    scope,
                    task_id,
                    target_id,
                    target_file_sha256,
                    target_rgba_sha256,
                    seat,
                    receipt,
                    psha,
                    next_batch,
                    seat_dir_str,
                    manifest_json,
                    now,
                ),
            )

        if local_stack is not None:
            claim.commit()
    finally:
        if local_stack is not None:
            local_stack.close()

    res: dict[str, Any] = {
        "scope": scope,
        "task_id": task_id,
        "target_id": target_id,
        "export_batch": next_batch,
        "isolation_claim": ISOLATION_CLAIM,
        "exported_seats": list(seats_to_export),
        "preserved_submitted_seats": sorted(submitted_seats),
        "seats": seats_payload,
    }
    if claim_stack is not None:
        res["_dir_claim"] = claim
    return res


def _reject_duplicate_json_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """Strict JSON object hook rejecting duplicate or conflicting keys at any nesting level."""
    result: dict[str, Any] = {}
    duplicates: list[str] = []
    for key, value in pairs:
        if key in result:
            duplicates.append(key)
        result[key] = value
    if duplicates:
        unique_dups = sorted(set(duplicates))
        raise ValidationError(
            "duplicate_json_key",
            (
                f"Review report JSON contains duplicate key(s): {', '.join(unique_dups)}. "
                "Duplicate or conflicting fields are strictly rejected."
            ),
            {"duplicate_keys": unique_dups},
        )
    return result


def _reject_nonstandard_json_constant(token: str) -> Any:
    """Reject non-RFC-8259 JSON constants (NaN, Infinity, -Infinity)."""
    raise ValidationError(
        "invalid_report_json",
        f"Review report JSON contains unsupported non-standard constant '{token}'.",
    )


def load_review_report_file(path: Path) -> dict[str, Any]:
    """Load and strictly parse a review submission JSON report file without leaking absolute paths.

    Rejects duplicate keys (including conflicting verdicts or nested duplicates) and
    non-standard JSON constants (NaN/Infinity) so later duplicate fields can never overwrite earlier ones.
    """
    if not path.is_file():
        raise ValidationError("report_file_missing", f"Review report file not found: {path.name}")
    try:
        raw_text = path.read_text(encoding="utf-8")
    except UnicodeDecodeError as exc:
        raise ValidationError(
            "invalid_report_json",
            f"Review report file {path.name} is not valid UTF-8 text.",
        ) from exc
    except OSError as exc:
        raise ValidationError(
            "report_file_unreadable",
            f"Unable to read review report file {path.name}: {exc.strerror or type(exc).__name__}",
        ) from exc
    try:
        raw = json.loads(
            raw_text,
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_nonstandard_json_constant,
        )
    except ValidationError:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ValidationError("invalid_report_json", f"Invalid review report JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise ValidationError("invalid_report_json", "Review report JSON root must be an object.")
    return raw


def _verify_exported_seat_packet(packet_row: sqlite3.Row) -> None:
    """Re-verify exported packet.json, subject.png, and Seat B reference images recorded in local SQLite.

    Never includes absolute paths in any error message or details payload.
    """
    seat = str(packet_row["seat"])
    seat_dir_str = packet_row["exported_seat_dir"]
    manifest_raw = packet_row["exported_manifest_json"]
    if not isinstance(seat_dir_str, str) or not seat_dir_str or not isinstance(manifest_raw, str) or not manifest_raw:
        raise IntegrityError(
            "exported_packet_missing",
            (
                f"Local exported packet record for Seat {seat} is missing; "
                "use --reissue to re-export this unsubmitted seat packet."
            ),
            {"seat": seat},
        )

    try:
        manifest = json.loads(manifest_raw)
    except (json.JSONDecodeError, ValueError, TypeError) as exc:
        raise IntegrityError(
            "exported_packet_tampered",
            f"Recorded export manifest for Seat {seat} is corrupted; use --reissue to re-export.",
            {"seat": seat},
        ) from exc
    if not isinstance(manifest, dict):
        raise IntegrityError(
            "exported_packet_tampered",
            f"Recorded export manifest for Seat {seat} is malformed; use --reissue to re-export.",
            {"seat": seat},
        )

    seat_dir = Path(seat_dir_str)
    if seat_dir.is_symlink() or not seat_dir.is_dir():
        raise IntegrityError(
            "exported_packet_missing",
            (
                f"Exported review packet directory for Seat {seat} is missing or invalid; "
                "submission rejected. Use --reissue to re-export this unsubmitted seat."
            ),
            {"seat": seat},
        )

    # 1. Verify packet.json bytes and semantic content match the original exported packet.
    packet_json_path = seat_dir / "packet.json"
    if packet_json_path.is_symlink() or not packet_json_path.is_file():
        raise IntegrityError(
            "exported_packet_missing",
            (
                f"Exported packet.json for Seat {seat} is missing; "
                "submission rejected. Use --reissue to re-export this unsubmitted seat."
            ),
            {"seat": seat, "file": "packet.json"},
        )
    try:
        actual_packet_bytes = packet_json_path.read_bytes()
    except OSError as exc:
        raise IntegrityError(
            "exported_packet_tampered",
            (
                f"Exported packet.json for Seat {seat} cannot be read ({exc.strerror or type(exc).__name__}); "
                "submission rejected."
            ),
            {"seat": seat, "file": "packet.json"},
        ) from exc

    if sha256_bytes(actual_packet_bytes) != manifest.get("packet_file_sha256"):
        raise IntegrityError(
            "exported_packet_tampered",
            (
                f"Exported packet.json for Seat {seat} was modified after export; "
                "submission rejected. Use --reissue to re-export this unsubmitted seat."
            ),
            {"seat": seat, "file": "packet.json"},
        )
    try:
        actual_packet_obj = json.loads(
            actual_packet_bytes.decode("utf-8"),
            object_pairs_hook=_reject_duplicate_json_keys,
            parse_constant=_reject_nonstandard_json_constant,
        )
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, ValidationError) as exc:
        raise IntegrityError(
            "exported_packet_tampered",
            f"Exported packet.json for Seat {seat} is not valid strict JSON; submission rejected.",
            {"seat": seat, "file": "packet.json"},
        ) from exc
    if (
        not isinstance(actual_packet_obj, dict)
        or sha256_json(actual_packet_obj) != manifest.get("packet_json_sha256")
        or actual_packet_obj.get("packet_sha256") != packet_row["packet_sha256"]
        or actual_packet_obj.get("receipt_code") != packet_row["receipt_code"]
        or actual_packet_obj.get("seat") != seat
        or actual_packet_obj.get("scope") != packet_row["scope"]
        or actual_packet_obj.get("subject_rgba_sha256") != packet_row["target_rgba_sha256"]
    ):
        raise IntegrityError(
            "exported_packet_tampered",
            (
                f"Exported packet.json content for Seat {seat} does not match the registered packet hash; "
                "submission rejected. Use --reissue to re-export this unsubmitted seat."
            ),
            {"seat": seat, "file": "packet.json"},
        )

    # 2. Verify subject.png file and RGBA hashes.
    subj_meta = manifest.get("subject")
    if not isinstance(subj_meta, dict):
        raise IntegrityError(
            "exported_packet_tampered",
            f"Recorded subject manifest for Seat {seat} is corrupted.",
            {"seat": seat, "file": "subject.png"},
        )
    subject_path = seat_dir / "subject.png"
    if subject_path.is_symlink() or not subject_path.is_file():
        raise IntegrityError(
            "exported_packet_missing",
            (
                f"Exported subject.png for Seat {seat} is missing; "
                "submission rejected. Use --reissue to re-export this unsubmitted seat."
            ),
            {"seat": seat, "file": "subject.png"},
        )
    try:
        _, subj_digest = read_and_inspect_png(subject_path)
    except (ValidationError, IntegrityError) as exc:
        raise IntegrityError(
            "exported_packet_tampered",
            (
                f"Exported subject.png for Seat {seat} failed PNG verification; "
                "submission rejected. Use --reissue to re-export this unsubmitted seat."
            ),
            {"seat": seat, "file": "subject.png"},
        ) from exc
    if (
        subj_digest.file_sha256 != subj_meta.get("file_sha256")
        or subj_digest.rgba_sha256 != subj_meta.get("rgba_sha256")
        or subj_digest.rgba_sha256 != packet_row["target_rgba_sha256"]
        or [subj_digest.width, subj_digest.height] != subj_meta.get("dimensions")
    ):
        raise IntegrityError(
            "exported_packet_tampered",
            (
                f"Exported subject.png for Seat {seat} does not match registered file/RGBA digest; "
                "submission rejected. Use --reissue to re-export this unsubmitted seat."
            ),
            {"seat": seat, "file": "subject.png"},
        )

    # 3. Verify Seat B exported reference images (and ensure no unexpected reference_*.png in Seat A/B).
    expected_refs = manifest.get("reference_images")
    if not isinstance(expected_refs, list):
        raise IntegrityError(
            "exported_packet_tampered",
            f"Recorded reference manifest for Seat {seat} is corrupted.",
            {"seat": seat},
        )
    expected_ref_names: set[str] = set()
    for ref in expected_refs:
        if not isinstance(ref, dict):
            raise IntegrityError(
                "exported_packet_tampered",
                f"Recorded reference entry for Seat {seat} is malformed.",
                {"seat": seat},
            )
        ref_filename = ref.get("filename")
        if (
            not isinstance(ref_filename, str)
            or not ref_filename
            or Path(ref_filename).name != ref_filename
        ):
            raise IntegrityError(
                "exported_packet_tampered",
                f"Recorded reference filename for Seat {seat} is invalid.",
                {"seat": seat},
            )
        expected_ref_names.add(ref_filename)
        ref_path = seat_dir / ref_filename
        if ref_path.is_symlink() or not ref_path.is_file():
            raise IntegrityError(
                "exported_packet_missing",
                (
                    f"Exported reference image '{ref_filename}' for Seat {seat} is missing; "
                    "submission rejected. Use --reissue to re-export this unsubmitted seat."
                ),
                {"seat": seat, "file": ref_filename},
            )
        try:
            _, ref_digest = read_and_inspect_png(ref_path)
        except (ValidationError, IntegrityError) as exc:
            raise IntegrityError(
                "exported_packet_tampered",
                (
                    f"Exported reference image '{ref_filename}' for Seat {seat} failed PNG verification; "
                    "submission rejected. Use --reissue to re-export this unsubmitted seat."
                ),
                {"seat": seat, "file": ref_filename},
            ) from exc
        if (
            ref_digest.file_sha256 != ref.get("file_sha256")
            or ref_digest.rgba_sha256 != ref.get("rgba_sha256")
            or [ref_digest.width, ref_digest.height] != ref.get("dimensions")
        ):
            raise IntegrityError(
                "exported_packet_tampered",
                (
                    f"Exported reference image '{ref_filename}' for Seat {seat} does not match "
                    "registered file/RGBA digest; submission rejected. "
                    "Use --reissue to re-export this unsubmitted seat."
                ),
                {"seat": seat, "file": ref_filename},
            )

    actual_ref_names = {p.name for p in seat_dir.glob("reference_*.png")}
    if actual_ref_names != expected_ref_names:
        raise IntegrityError(
            "exported_packet_tampered",
            (
                f"Unexpected or missing reference image file(s) in exported Seat {seat} packet; "
                "submission rejected. Use --reissue to re-export this unsubmitted seat."
            ),
            {"seat": seat},
        )


def submit_review_in_tx(
    store: WorkspaceStore,
    conn: sqlite3.Connection,
    *,
    expected_scope: str | None,
    expected_task_id: str | None,
    seat: Any,
    receipt_code: Any,
    packet_sha256: Any,
    verdict: Any,
    evidence: Any,
    summary: Any,
    issues: Any = None,
    reviewer_label: Any = "",
    subject_rgba_sha256: Any = None,
    report_scope: Any = None,
    from_report: bool = False,
    is_demo_simulated: bool = False,
) -> dict[str, Any]:
    """Validate receipt binding, exported packet integrity, and persist a review submission atomically."""
    if from_report:
        if report_scope is None:
            raise ValidationError(
                "missing_scope",
                "Review report JSON must explicitly include a non-empty string field 'scope'.",
            )
        if not isinstance(report_scope, str):
            raise ValidationError("invalid_scope", "Field 'scope' must be a string.")
        clean_report_scope = report_scope.strip()
        if not clean_report_scope:
            raise ValidationError(
                "missing_scope",
                "Review report JSON field 'scope' must be a non-empty string.",
            )
        if expected_scope is not None and clean_report_scope != expected_scope:
            raise IntegrityError(
                "scope_mismatch",
                f"Review report scope '{clean_report_scope}' does not match expected scope '{expected_scope}'.",
            )
    elif report_scope is not None:
        if not isinstance(report_scope, str):
            raise ValidationError("invalid_scope", "Field 'scope' must be a string.")
        clean_report_scope = report_scope.strip()
        if clean_report_scope and expected_scope is not None and clean_report_scope != expected_scope:
            raise IntegrityError(
                "scope_mismatch",
                f"Review report scope '{clean_report_scope}' does not match expected scope '{expected_scope}'.",
            )

    if not isinstance(seat, str):
        raise ValidationError("invalid_seat", "Field 'seat' must be a string ('A' or 'B').")
    clean_seat = seat.strip().upper()
    if clean_seat not in VALID_SEATS:
        raise ValidationError("invalid_seat", f"Seat must be 'A' or 'B', got '{seat}'.")

    if not isinstance(verdict, str):
        raise ValidationError("invalid_verdict", "Field 'verdict' must be a string.")
    clean_verdict = verdict.strip().lower()
    if clean_verdict not in VALID_VERDICTS:
        raise ValidationError(
            "invalid_verdict",
            f"Verdict must be one of {list(VALID_VERDICTS)}, got '{verdict}'.",
        )

    if not isinstance(receipt_code, str):
        raise ValidationError("invalid_receipt_code", "Field 'receipt_code' must be a string.")
    clean_receipt = receipt_code.strip()
    if not clean_receipt:
        raise ValidationError("missing_receipt_code", "receipt_code is required.")

    if not isinstance(packet_sha256, str):
        raise ValidationError("invalid_packet_sha256", "Field 'packet_sha256' must be a string.")
    clean_packet_sha = packet_sha256.strip().lower()
    if not clean_packet_sha:
        raise ValidationError("missing_packet_sha256", "packet_sha256 is required.")

    clean_subject_rgba: str | None = None
    if from_report:
        if subject_rgba_sha256 is None:
            raise ValidationError(
                "missing_subject_rgba_sha256",
                "Review report JSON must explicitly include a non-empty string field 'subject_rgba_sha256'.",
            )
        if not isinstance(subject_rgba_sha256, str):
            raise ValidationError(
                "invalid_subject_rgba_sha256",
                "Field 'subject_rgba_sha256' must be a non-empty string.",
            )
        clean_subject_rgba = subject_rgba_sha256.strip().lower()
        if not clean_subject_rgba:
            raise ValidationError(
                "missing_subject_rgba_sha256",
                "Review report JSON field 'subject_rgba_sha256' must be a non-empty string.",
            )
    else:
        if subject_rgba_sha256 is not None and not isinstance(subject_rgba_sha256, str):
            raise ValidationError(
                "invalid_subject_rgba_sha256",
                "Field 'subject_rgba_sha256' must be a string or null.",
            )
        if isinstance(subject_rgba_sha256, str) and subject_rgba_sha256.strip():
            clean_subject_rgba = subject_rgba_sha256.strip().lower()

    if issues is None:
        issues_list: list[str] = []
    elif isinstance(issues, list) and all(isinstance(i, str) for i in issues):
        issues_list = [i.strip() for i in issues if i.strip()]
    else:
        raise ValidationError("invalid_issues_format", "Field 'issues' must be a list of strings.")

    if not isinstance(summary, str):
        raise ValidationError("invalid_summary", "Field 'summary' must be a string.")
    clean_summary = summary.strip()

    if not isinstance(reviewer_label, str):
        raise ValidationError("invalid_reviewer_label", "Field 'reviewer_label' must be a string.")
    clean_reviewer = reviewer_label.strip()

    evidence_sufficient, evidence_issue, cleaned_evidence = evaluate_evidence(evidence)

    packet = conn.execute(
        "SELECT * FROM review_packets WHERE receipt_code = ?",
        (clean_receipt,),
    ).fetchone()
    if packet is None:
        raise IntegrityError(
            "unknown_receipt",
            "Receipt code is not recognized in this workspace.",
        )

    if expected_scope is not None and packet["scope"] != expected_scope:
        raise IntegrityError(
            "scope_mismatch",
            f"Receipt code belongs to scope '{packet['scope']}', not '{expected_scope}'.",
        )

    if expected_task_id is not None and packet["task_id"] != expected_task_id:
        raise IntegrityError(
            "task_mismatch",
            f"Receipt code belongs to task '{packet['task_id']}', not '{expected_task_id}'.",
        )

    if packet["seat"] != clean_seat:
        raise IntegrityError(
            "seat_mismatch",
            f"Cross-seat submission rejected: receipt belongs to Seat {packet['seat']}, not Seat {clean_seat}.",
            {"expected_seat": packet["seat"], "submitted_seat": clean_seat},
        )

    if packet["packet_sha256"] != clean_packet_sha:
        raise IntegrityError(
            "packet_tampered",
            "Submitted packet_sha256 does not match the exported blind review packet.",
        )

    if clean_subject_rgba is not None:
        if clean_subject_rgba != packet["target_rgba_sha256"]:
            raise IntegrityError(
                "candidate_tampered",
                "Submitted subject_rgba_sha256 does not match the bound image digest.",
            )

    if packet["status"] == "expired":
        raise IntegrityError(
            "expired_receipt",
            "Receipt code is expired (superseded by a newer round or reissued packet).",
        )

    # Confirm the target is still active and verify its stored blob.
    if packet["scope"] == "2d":
        target_row = conn.execute(
            "SELECT candidate_id, is_active, status, blob_relpath, file_sha256, rgba_sha256 "
            "FROM candidates WHERE candidate_id = ?",
            (packet["target_id"],),
        ).fetchone()
    else:
        target_row = conn.execute(
            "SELECT render_id, model_id, is_active, status, blob_relpath, file_sha256, rgba_sha256 "
            "FROM model_renders WHERE render_id = ?",
            (packet["target_id"],),
        ).fetchone()

    if target_row is None or int(target_row["is_active"]) != 1:
        raise IntegrityError(
            "expired_receipt",
            "Receipt code belongs to a superseded or inactive candidate/render.",
        )
    if target_row["file_sha256"] != packet["target_file_sha256"]:
        raise IntegrityError(
            "target_binding_mismatch",
            "Target content digest no longer matches packet binding.",
        )
    blob_path = store.verify_blob(target_row["blob_relpath"], target_row["file_sha256"])
    blob_digest = inspect_png(blob_path)
    if blob_digest.rgba_sha256 != packet["target_rgba_sha256"]:
        raise IntegrityError(
            "stored_target_tampered",
            "Stored target RGBA digest failed re-verification.",
        )

    submission_sha = sha256_json(
        {
            "scope": packet["scope"],
            "task_id": packet["task_id"],
            "target_id": packet["target_id"],
            "seat": clean_seat,
            "receipt_code": clean_receipt,
            "packet_sha256": clean_packet_sha,
            "verdict": clean_verdict,
            "evidence": cleaned_evidence,
            "summary": clean_summary,
            "issues": issues_list,
            "reviewer_label": clean_reviewer,
        }
    )

    existing = conn.execute(
        "SELECT * FROM review_submissions WHERE receipt_code = ?",
        (clean_receipt,),
    ).fetchone()
    if existing is not None:
        if existing["submission_sha256"] == submission_sha:
            return {
                "ok": True,
                "idempotent_replay": True,
                "submission_id": existing["submission_id"],
                "scope": existing["scope"],
                "task_id": existing["task_id"],
                "target_id": existing["target_id"],
                "seat": existing["seat"],
                "verdict": existing["verdict"],
                "evidence_sufficient": bool(existing["evidence_sufficient"]),
                "evidence_issue": existing["evidence_issue"],
                "is_demo_simulated": bool(existing["is_demo_simulated"]),
            }
        raise IntegrityError(
            "duplicate_conflict",
            (
                "Duplicate submission with conflicting payload for an already-recorded receipt code. "
                "Submitted votes are permanent; register a new revision instead of altering a recorded vote."
            ),
            {"seat": clean_seat, "receipt_code": clean_receipt},
        )

    if packet["scope"] == "2d":
        if target_row["status"] not in ("registered", "in_review"):
            raise StateError(
                "candidate_not_open_for_review",
                f"Active candidate is in status '{target_row['status']}' and cannot accept new review submissions.",
            )
    else:
        model_row = conn.execute(
            "SELECT approval_status FROM model_assets WHERE model_id = ?",
            (target_row["model_id"],),
        ).fetchone()
        if model_row is not None and model_row["approval_status"] == "signed_off":
            raise StateError(
                "model_already_signed_off",
                f"Model '{target_row['model_id']}' is already signed off and immutable.",
            )
        if target_row["status"] not in ("registered", "in_review"):
            raise StateError(
                "render_not_open_for_review",
                f"Render is in status '{target_row['status']}' and cannot accept new review submissions.",
            )

    # Re-verify exported seat packet on disk (packet.json, subject.png, and Seat B reference images)
    # recorded in local private SQLite before accepting this seat's vote.
    _verify_exported_seat_packet(packet)

    now = utc_now()
    submission_id = new_id("sub")
    conn.execute(
        """
        INSERT INTO review_submissions (
            submission_id, packet_id, scope, task_id, target_id, seat,
            receipt_code, packet_sha256, verdict,
            evidence_json, evidence_sufficient, evidence_issue,
            summary, issues_json, reviewer_label,
            submission_sha256, is_demo_simulated, submitted_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            submission_id,
            packet["packet_id"],
            packet["scope"],
            packet["task_id"],
            packet["target_id"],
            clean_seat,
            clean_receipt,
            clean_packet_sha,
            clean_verdict,
            json.dumps(cleaned_evidence, ensure_ascii=False),
            1 if evidence_sufficient else 0,
            evidence_issue,
            clean_summary,
            json.dumps(issues_list, ensure_ascii=False),
            clean_reviewer,
            submission_sha,
            1 if is_demo_simulated else 0,
            now,
        ),
    )
    conn.execute(
        "UPDATE review_packets SET status = 'submitted' WHERE packet_id = ?",
        (packet["packet_id"],),
    )

    if packet["scope"] == "2d":
        if target_row["status"] == "registered":
            conn.execute(
                "UPDATE candidates SET status = 'in_review', updated_at = ? WHERE candidate_id = ?",
                (now, packet["target_id"]),
            )
            conn.execute(
                "UPDATE tasks SET status = 'in_review', updated_at = ? WHERE task_id = ?",
                (now, packet["task_id"]),
            )
    else:
        if target_row["status"] == "registered":
            conn.execute(
                "UPDATE model_renders SET status = 'in_review', updated_at = ? WHERE render_id = ?",
                (now, packet["target_id"]),
            )

    return {
        "ok": True,
        "idempotent_replay": False,
        "submission_id": submission_id,
        "scope": packet["scope"],
        "task_id": packet["task_id"],
        "target_id": packet["target_id"],
        "seat": clean_seat,
        "verdict": clean_verdict,
        "evidence_sufficient": evidence_sufficient,
        "evidence_issue": evidence_issue,
        "is_demo_simulated": is_demo_simulated,
    }


def evaluate_dual_adjudication(
    conn: sqlite3.Connection,
    *,
    scope: str,
    target_id: str,
    protected_report: ProtectedRegionReport | None = None,
) -> dict[str, Any]:
    """Evaluate active Seat A and Seat B submissions and compute structured adjudication."""
    packets = conn.execute(
        """
        SELECT p.*, s.submission_id, s.verdict, s.evidence_json,
               s.evidence_sufficient, s.evidence_issue, s.summary, s.issues_json,
               s.is_demo_simulated, s.submitted_at
        FROM review_packets p
        LEFT JOIN review_submissions s ON s.packet_id = p.packet_id
        WHERE p.scope = ? AND p.target_id = ? AND p.status IN ('active', 'submitted')
        ORDER BY p.seat ASC
        """,
        (scope, target_id),
    ).fetchall()

    by_seat = {row["seat"]: row for row in packets}
    if "A" not in by_seat or "B" not in by_seat:
        raise StateError(
            "review_packets_missing",
            "Both Seat A and Seat B review packets must be exported before adjudicating.",
        )

    missing_seats = [
        seat for seat in ("A", "B") if by_seat[seat]["submission_id"] is None
    ]
    if missing_seats:
        raise StateError(
            "incomplete_reviews",
            f"Cannot adjudicate yet; waiting for review submission from seat(s): {', '.join(missing_seats)}.",
            {"missing_seats": missing_seats},
        )

    sub_a = by_seat["A"]
    sub_b = by_seat["B"]
    verdict_a = str(sub_a["verdict"])
    verdict_b = str(sub_b["verdict"])
    ev_a = bool(sub_a["evidence_sufficient"])
    ev_b = bool(sub_b["evidence_sufficient"])

    protected_violation = protected_report is not None and not protected_report.passed
    reasons: list[str] = []

    if protected_violation:
        reasons.append("protected_region_violation")

    if verdict_a == "reject" and verdict_b == "reject":
        reasons.append("both_rejected")
    elif verdict_a != verdict_b:
        if "uncertain" in (verdict_a, verdict_b):
            reasons.append("reviewer_uncertain")
        reasons.append("seat_disagreement")
    elif verdict_a == "uncertain":
        reasons.append("reviewer_uncertain")

    if not ev_a:
        reasons.append("missing_evidence_seat_a")
    if not ev_b:
        reasons.append("missing_evidence_seat_b")

    if protected_violation:
        outcome = "rejected"
    elif verdict_a == "reject" and verdict_b == "reject":
        if ev_a and ev_b:
            outcome = "rejected"
        else:
            outcome = "needs_human_check"
    elif verdict_a == "approve" and verdict_b == "approve":
        if ev_a and ev_b:
            outcome = "approved_for_signoff"
            reasons.append("both_approved_with_evidence")
        else:
            outcome = "needs_human_check"
    else:
        outcome = "needs_human_check"

    return {
        "outcome": outcome,
        "reasons": reasons,
        "isolation_claim": ISOLATION_CLAIM,
        "protected_region": protected_report.to_dict() if protected_report is not None else None,
        "seats": {
            "A": {
                "submission_id": sub_a["submission_id"],
                "verdict": verdict_a,
                "evidence_sufficient": ev_a,
                "evidence_issue": sub_a["evidence_issue"],
                "evidence_count": len(json.loads(sub_a["evidence_json"])),
                "is_demo_simulated": bool(sub_a["is_demo_simulated"]),
            },
            "B": {
                "submission_id": sub_b["submission_id"],
                "verdict": verdict_b,
                "evidence_sufficient": ev_b,
                "evidence_issue": sub_b["evidence_issue"],
                "evidence_count": len(json.loads(sub_b["evidence_json"])),
                "is_demo_simulated": bool(sub_b["is_demo_simulated"]),
            },
        },
        "adjudicated_at": utc_now(),
    }
