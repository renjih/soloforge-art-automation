"""Core 2D art workflow: tasks, candidates, restoration, sign-off, clean delivery, and status."""

from __future__ import annotations

import contextlib
import json
import shlex
import sqlite3
from pathlib import Path
from typing import Any

from sfart import ISOLATION_CLAIM, PACKAGE_NAME, __version__
from sfart.db import WorkspaceStore, new_id, sha256_json, utc_now, validate_identifier
from sfart.errors import IntegrityError, StateError, ValidationError
from sfart.fs import ExclusiveEmptyDirClaim
from sfart.imaging import (
    EditRect,
    ProtectedRegionReport,
    compare_protected_region,
    inspect_png,
    inspect_png_bytes,
    read_and_inspect_png,
    render_stripped_png_bytes,
    restore_outside_edit_rect,
)
from sfart.review import (
    DEFAULT_NEUTRAL_QUESTIONS,
    evaluate_dual_adjudication,
    export_blind_packets_in_tx,
    submit_review_in_tx,
)

# Candidate statuses that block registering a new candidate (still active/unclosed).
_BLOCKING_CANDIDATE_STATUSES = frozenset(
    {"registered", "in_review", "approved_for_signoff", "signed_off", "delivered"}
)

# Candidate statuses from which a user can register a new revised round.
_REPLACEABLE_CANDIDATE_STATUSES = frozenset({"rejected", "needs_human_check"})


def _get_task_row(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if row is None:
        raise ValidationError("task_not_found", f"Task '{task_id}' does not exist.")
    return row


def _get_active_candidate(conn: sqlite3.Connection, task_id: str) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT * FROM candidates WHERE task_id = ? AND is_active = 1",
        (task_id,),
    ).fetchone()


def _parse_edit_rect(task_row: sqlite3.Row) -> EditRect | None:
    raw = task_row["edit_rect_json"]
    if not raw:
        return None
    return EditRect.from_dict(json.loads(raw))


def _verify_task_baseline(
    store: WorkspaceStore,
    task_row: sqlite3.Row,
) -> Path | None:
    if not task_row["baseline_relpath"]:
        return None
    path = store.verify_blob(task_row["baseline_relpath"], task_row["baseline_file_sha256"])
    digest = inspect_png(path)
    if digest.rgba_sha256 != task_row["baseline_rgba_sha256"]:
        raise IntegrityError(
            "baseline_rgba_tampered",
            "Stored baseline image RGBA digest does not match recorded digest.",
        )
    if digest.width != task_row["baseline_width"] or digest.height != task_row["baseline_height"]:
        raise IntegrityError(
            "baseline_dimensions_tampered",
            "Stored baseline dimensions do not match recorded metadata.",
        )
    return path


def _verify_task_references(
    store: WorkspaceStore,
    task_row: sqlite3.Row,
) -> list[Path]:
    """Verify every Seat B reference blob exists and matches recorded file + RGBA digests."""
    raw_refs = task_row["references_json"]
    refs = json.loads(raw_refs) if raw_refs else []
    if not isinstance(refs, list):
        raise IntegrityError(
            "references_metadata_corrupted",
            "Task reference metadata is corrupted.",
        )
    verified_paths: list[Path] = []
    for idx, ref in enumerate(refs):
        if not isinstance(ref, dict):
            raise IntegrityError(
                "references_metadata_corrupted",
                f"Task reference entry #{idx + 1} is malformed.",
            )
        relpath = ref.get("relpath")
        expected_file_sha = ref.get("file_sha256")
        expected_rgba_sha = ref.get("rgba_sha256")
        if (
            not isinstance(relpath, str)
            or not isinstance(expected_file_sha, str)
            or not isinstance(expected_rgba_sha, str)
        ):
            raise IntegrityError(
                "references_metadata_corrupted",
                f"Task reference entry #{idx + 1} is missing required digest metadata.",
            )
        ref_path = store.verify_blob(relpath, expected_file_sha)
        digest = inspect_png(ref_path)
        if digest.rgba_sha256 != expected_rgba_sha:
            raise IntegrityError(
                "reference_rgba_tampered",
                f"Stored Seat B reference image #{idx + 1} RGBA digest does not match recorded digest.",
            )
        if "width" in ref and "height" in ref:
            if digest.width != int(ref["width"]) or digest.height != int(ref["height"]):
                raise IntegrityError(
                    "reference_dimensions_tampered",
                    f"Stored Seat B reference image #{idx + 1} dimensions do not match recorded metadata.",
                )
        verified_paths.append(ref_path)
    return verified_paths


def _verify_candidate_blob(
    store: WorkspaceStore,
    cand_row: sqlite3.Row,
) -> Path:
    path = store.verify_blob(cand_row["blob_relpath"], cand_row["file_sha256"])
    digest = inspect_png(path)
    if digest.rgba_sha256 != cand_row["rgba_sha256"]:
        raise IntegrityError(
            "candidate_rgba_tampered",
            "Stored candidate image RGBA digest does not match recorded digest.",
        )
    if digest.width != cand_row["width"] or digest.height != cand_row["height"]:
        raise IntegrityError(
            "candidate_dimensions_tampered",
            "Stored candidate dimensions do not match recorded metadata.",
        )
    return path


def create_task(
    store: WorkspaceStore,
    *,
    goal: str,
    max_reworks: int,
    baseline_path: Path | None = None,
    edit_rect: EditRect | None = None,
    reference_paths: list[Path] | None = None,
    requirements: list[str] | None = None,
    neutral_questions: list[str] | None = None,
    max_generations: int | None = None,
    task_id: str | None = None,
) -> dict[str, Any]:
    """Create a new 2D art review task with verified baseline/reference copies."""
    clean_goal = goal.strip()
    if not clean_goal:
        raise ValidationError("missing_goal", "Task --goal must be a non-empty string.")
    if max_reworks < 0:
        raise ValidationError("invalid_max_reworks", "--max-reworks must be >= 0.")

    gen_cap = (max_reworks + 1) if max_generations is None else max_generations
    if gen_cap < 0:
        raise ValidationError("invalid_max_generations", "--max-generations must be >= 0.")

    refs = list(reference_paths or [])
    reqs = [r.strip() for r in (requirements or []) if r.strip()]
    if not refs and not reqs:
        raise ValidationError(
            "missing_seat_b_grounding",
            "Provide at least one --reference PNG or one confirmed neutral --requirement for Seat B.",
        )

    if edit_rect is not None and baseline_path is None:
        raise ValidationError(
            "edit_rect_requires_baseline",
            "--edit-rect requires --baseline so protected pixels outside the rectangle can be verified.",
        )

    final_task_id = (
        validate_identifier(task_id, "task_id") if task_id is not None else new_id("task")
    )

    base_bytes: bytes | None = None
    base_digest = None
    if baseline_path is not None:
        base_bytes, base_digest = read_and_inspect_png(baseline_path)
        if edit_rect is not None:
            edit_rect.validate_within(base_digest.width, base_digest.height)

    inspected_refs: list[tuple[bytes, Any]] = []
    for ref_path in refs:
        inspected_refs.append(read_and_inspect_png(ref_path))

    questions = (
        [q.strip() for q in neutral_questions if q.strip()]
        if neutral_questions
        else list(DEFAULT_NEUTRAL_QUESTIONS)
    )
    now = utc_now()

    baseline_rel: str | None = None
    baseline_file_sha: str | None = None
    baseline_rgba_sha: str | None = None
    baseline_w: int | None = None
    baseline_h: int | None = None
    stored_refs: list[dict[str, Any]] = []

    with store.transaction() as conn:
        exists = conn.execute(
            "SELECT 1 FROM tasks WHERE task_id = ?", (final_task_id,)
        ).fetchone()
        if exists is not None:
            raise StateError("task_already_exists", f"Task '{final_task_id}' already exists.")

        if base_bytes is not None and base_digest is not None:
            baseline_rel, baseline_file_sha = store.store_verified_bytes(
                base_bytes, "png", expected_sha256=base_digest.file_sha256
            )
            if baseline_file_sha != base_digest.file_sha256:
                raise IntegrityError(
                    "source_file_changed",
                    "Baseline file digest mismatch between inspection and blob storage.",
                )
            baseline_rgba_sha = base_digest.rgba_sha256
            baseline_w = base_digest.width
            baseline_h = base_digest.height

        for ref_bytes, ref_digest in inspected_refs:
            ref_rel, ref_sha = store.store_verified_bytes(
                ref_bytes, "png", expected_sha256=ref_digest.file_sha256
            )
            if ref_sha != ref_digest.file_sha256:
                raise IntegrityError(
                    "source_file_changed",
                    "Reference file digest mismatch between inspection and blob storage.",
                )
            stored_refs.append(
                {
                    "relpath": ref_rel,
                    "file_sha256": ref_sha,
                    "rgba_sha256": ref_digest.rgba_sha256,
                    "width": ref_digest.width,
                    "height": ref_digest.height,
                }
            )

        conn.execute(
            """
            INSERT INTO tasks (
                task_id, goal, status, max_reworks, max_generations,
                baseline_relpath, baseline_file_sha256, baseline_rgba_sha256,
                baseline_width, baseline_height, edit_rect_json,
                references_json, requirements_json, neutral_questions_json,
                created_at, updated_at
            ) VALUES (?, ?, 'created', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                final_task_id,
                clean_goal,
                max_reworks,
                gen_cap,
                baseline_rel,
                baseline_file_sha,
                baseline_rgba_sha,
                baseline_w,
                baseline_h,
                json.dumps(edit_rect.to_dict()) if edit_rect is not None else None,
                json.dumps(stored_refs),
                json.dumps(reqs, ensure_ascii=False),
                json.dumps(questions, ensure_ascii=False),
                now,
                now,
            ),
        )

    return {
        "ok": True,
        "task_id": final_task_id,
        "goal": clean_goal,
        "status": "created",
        "max_reworks": max_reworks,
        "max_generations": gen_cap,
        "has_baseline": baseline_rel is not None,
        "baseline_dimensions": [baseline_w, baseline_h] if baseline_w is not None else None,
        "edit_rect": edit_rect.to_dict() if edit_rect is not None else None,
        "reference_count": len(stored_refs),
        "requirement_count": len(reqs),
        "isolation_claim": ISOLATION_CLAIM,
    }


def register_candidate(
    store: WorkspaceStore,
    *,
    task_id: str,
    image_path: Path | None = None,
    from_gen_key: str | None = None,
    note: str = "",
) -> dict[str, Any]:
    """Register a single active candidate PNG bound by content hash."""
    if (image_path is None) == (from_gen_key is None):
        raise ValidationError(
            "candidate_source_required",
            "Specify exactly one of --image <png> or --from-gen-key <key>.",
        )

    with store.transaction() as conn:
        task_row = _get_task_row(conn, task_id)
        if task_row["status"] in ("signed_off", "delivered"):
            raise StateError(
                "task_already_closed",
                f"Task '{task_id}' is already {task_row['status']}; cannot register new candidates.",
            )

        active = _get_active_candidate(conn, task_id)
        if active is not None:
            if active["status"] in _BLOCKING_CANDIDATE_STATUSES:
                raise StateError(
                    "active_candidate_exists",
                    (
                        f"Task '{task_id}' already has active candidate '{active['candidate_id']}' "
                        f"(round {active['round_no']}, status={active['status']}). "
                        "Only one active candidate per task is allowed at a time."
                    ),
                    {
                        "active_candidate_id": active["candidate_id"],
                        "round_no": active["round_no"],
                        "status": active["status"],
                    },
                )
            if active["status"] not in _REPLACEABLE_CANDIDATE_STATUSES:
                raise StateError(
                    "invalid_candidate_state",
                    f"Cannot replace candidate in status '{active['status']}'.",
                )

        max_round_row = conn.execute(
            "SELECT COALESCE(MAX(round_no), 0) AS max_round FROM candidates WHERE task_id = ?",
            (task_id,),
        ).fetchone()
        next_round = int(max_round_row["max_round"]) + 1
        reworks_needed = next_round - 1
        max_reworks = int(task_row["max_reworks"])
        if reworks_needed > max_reworks:
            raise StateError(
                "rework_limit_exceeded",
                (
                    f"Rework limit reached ({max_reworks} reworks max; round {next_round} would require "
                    f"{reworks_needed} reworks). Stopping without silent bypass."
                ),
                {"max_reworks": max_reworks, "attempted_round": next_round},
            )

        open_gens = conn.execute(
            """
            SELECT idempotency_key, status FROM generation_requests
            WHERE task_id = ? AND status IN ('authorized', 'awaiting_artifact')
            ORDER BY created_at ASC
            """,
            (task_id,),
        ).fetchall()
        if open_gens:
            summary_list = ", ".join(
                f"{r['idempotency_key']} ({r['status']})" for r in open_gens
            )
            raise StateError(
                "open_generation_receipt_pending",
                (
                    f"Cannot register a candidate while generation request(s) remain open: {summary_list}. "
                    "Record `sfart gen receipt --status delivered --artifact <png>` (received_verified) "
                    "or `--status failed` before registering a candidate."
                ),
                {
                    "open_generation_requests": [
                        {"idempotency_key": r["idempotency_key"], "status": r["status"]}
                        for r in open_gens
                    ]
                },
            )

        # Resolve image source (direct path or verified generation handoff artifact).
        if from_gen_key is not None:
            gen_row = conn.execute(
                "SELECT * FROM generation_requests WHERE task_id = ? AND idempotency_key = ?",
                (task_id, from_gen_key.strip()),
            ).fetchone()
            if gen_row is None:
                raise ValidationError(
                    "gen_key_not_found",
                    f"No generation request found for key '{from_gen_key}' on task '{task_id}'.",
                )
            if gen_row["status"] != "received_verified" or not gen_row["artifact_relpath"]:
                raise StateError(
                    "gen_artifact_not_ready",
                    (
                        f"Generation request '{from_gen_key}' is in status '{gen_row['status']}' "
                        "and does not have a verified artifact yet."
                    ),
                )
            source_path = store.verify_blob(
                gen_row["artifact_relpath"], gen_row["artifact_file_sha256"]
            )
            cand_bytes, cand_digest = read_and_inspect_png(source_path)
            if (
                cand_digest.file_sha256 != gen_row["artifact_file_sha256"]
                or cand_digest.rgba_sha256 != gen_row["artifact_rgba_sha256"]
            ):
                raise IntegrityError(
                    "gen_artifact_tampered",
                    "Stored generation artifact digest no longer matches verified receipt.",
                )
        else:
            assert image_path is not None
            cand_bytes, cand_digest = read_and_inspect_png(image_path)

        # Enforce baseline dimension match before touching DB state.
        baseline_path = _verify_task_baseline(store, task_row)
        if baseline_path is not None:
            if (
                cand_digest.width != int(task_row["baseline_width"])
                or cand_digest.height != int(task_row["baseline_height"])
            ):
                raise ValidationError(
                    "dimension_mismatch",
                    (
                        f"Candidate dimensions {cand_digest.width}x{cand_digest.height} do not match "
                        f"baseline dimensions {task_row['baseline_width']}x{task_row['baseline_height']}."
                    ),
                    {
                        "baseline_size": [
                            int(task_row["baseline_width"]),
                            int(task_row["baseline_height"]),
                        ],
                        "candidate_size": [cand_digest.width, cand_digest.height],
                    },
                )

        # Content-based versioning: refuse re-registering identical RGBA content already tried!
        prior_same = conn.execute(
            """
            SELECT candidate_id, round_no, status
            FROM candidates
            WHERE task_id = ? AND (rgba_sha256 = ? OR file_sha256 = ?)
            ORDER BY round_no DESC
            LIMIT 1
            """,
            (task_id, cand_digest.rgba_sha256, cand_digest.file_sha256),
        ).fetchone()
        if prior_same is not None:
            raise StateError(
                "duplicate_candidate_content",
                (
                    f"Image content matches already-recorded round {prior_same['round_no']} "
                    f"({prior_same['candidate_id']}, status={prior_same['status']}). "
                    "Versions are bound by image content, not filename; provide revised pixel content."
                ),
                {
                    "matched_candidate_id": prior_same["candidate_id"],
                    "matched_round": prior_same["round_no"],
                    "rgba_sha256": cand_digest.rgba_sha256,
                },
            )

        blob_rel, blob_sha = store.store_verified_bytes(
            cand_bytes, "png", expected_sha256=cand_digest.file_sha256
        )
        if blob_sha != cand_digest.file_sha256:
            raise IntegrityError(
                "source_file_changed",
                "Candidate file digest mismatch between inspection and blob storage.",
            )
        verified_blob = store.verify_blob(blob_rel, blob_sha)

        edit_rect = _parse_edit_rect(task_row)
        protected_report: ProtectedRegionReport | None = None
        if baseline_path is not None and edit_rect is not None:
            protected_report, _ = compare_protected_region(
                baseline_path, verified_blob, edit_rect
            )

        now = utc_now()
        if active is not None:
            conn.execute(
                """
                UPDATE candidates
                SET is_active = 0, status = 'superseded', updated_at = ?
                WHERE candidate_id = ?
                """,
                (now, active["candidate_id"]),
            )
            # Expire all packets from the previous round.
            conn.execute(
                """
                UPDATE review_packets
                SET status = 'expired'
                WHERE scope = '2d' AND target_id = ? AND status IN ('active', 'submitted')
                """,
                (active["candidate_id"],),
            )

        candidate_id = new_id("cand")
        conn.execute(
            """
            INSERT INTO candidates (
                candidate_id, task_id, round_no, is_active, status,
                blob_relpath, file_sha256, rgba_sha256, width, height,
                protected_checked, protected_total_pixels, protected_changed_pixels,
                inside_changed_pixels, max_outside_delta, outside_diff_bbox_json,
                adjudication_json, notes, created_at, updated_at
            ) VALUES (?, ?, ?, 1, 'registered', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?, ?)
            """,
            (
                candidate_id,
                task_id,
                next_round,
                blob_rel,
                blob_sha,
                cand_digest.rgba_sha256,
                cand_digest.width,
                cand_digest.height,
                1 if protected_report is not None else 0,
                protected_report.protected_total_pixels if protected_report else None,
                protected_report.protected_changed_pixels if protected_report else None,
                protected_report.inside_changed_pixels if protected_report else None,
                protected_report.max_outside_delta if protected_report else None,
                json.dumps(list(protected_report.outside_diff_bbox))
                if (protected_report and protected_report.outside_diff_bbox)
                else None,
                note.strip(),
                now,
                now,
            ),
        )
        conn.execute(
            "UPDATE tasks SET status = 'in_review', updated_at = ? WHERE task_id = ?",
            (now, task_id),
        )

    return {
        "ok": True,
        "task_id": task_id,
        "candidate_id": candidate_id,
        "round_no": next_round,
        "reworks_used": reworks_needed,
        "max_reworks": max_reworks,
        "file_sha256": blob_sha,
        "rgba_sha256": cand_digest.rgba_sha256,
        "dimensions": [cand_digest.width, cand_digest.height],
        "protected_region": protected_report.to_dict() if protected_report else None,
    }


def export_task_review_packets(
    store: WorkspaceStore,
    *,
    task_id: str,
    out_dir: Path,
    reissue: bool = False,
) -> dict[str, Any]:
    """Export Seat A and Seat B anonymous review packets for the active 2D candidate."""
    with contextlib.ExitStack() as claim_stack:
        dir_claim: ExclusiveEmptyDirClaim | None = None
        with store.transaction() as conn:
            task_row = _get_task_row(conn, task_id)
            cand = _get_active_candidate(conn, task_id)
            if cand is None:
                raise StateError(
                    "no_active_candidate",
                    f"Task '{task_id}' has no active candidate to export for review.",
                )
            if cand["status"] not in ("registered", "in_review"):
                raise StateError(
                    "candidate_not_open_for_review",
                    f"Active candidate '{cand['candidate_id']}' is in status '{cand['status']}' and cannot export review packets.",
                )

            result = export_blind_packets_in_tx(
                store,
                conn,
                scope="2d",
                task_id=task_id,
                target_id=cand["candidate_id"],
                target_blob_relpath=cand["blob_relpath"],
                target_file_sha256=cand["file_sha256"],
                target_rgba_sha256=cand["rgba_sha256"],
                out_dir=out_dir,
                neutral_questions=json.loads(task_row["neutral_questions_json"]),
                reference_blobs=json.loads(task_row["references_json"]),
                neutral_requirements=json.loads(task_row["requirements_json"]),
                reissue=reissue,
                claim_stack=claim_stack,
            )
            dir_claim = result.pop("_dir_claim", None)
            now = utc_now()
            conn.execute(
                "UPDATE candidates SET status = 'in_review', updated_at = ? WHERE candidate_id = ?",
                (now, cand["candidate_id"]),
            )
            conn.execute(
                "UPDATE tasks SET status = 'in_review', updated_at = ? WHERE task_id = ?",
                (now, task_id),
            )
        # SQLite transaction committed cleanly; finalize exclusive directory outputs.
        if dir_claim is not None:
            dir_claim.commit()

    result["ok"] = True
    result["round_no"] = int(cand["round_no"])
    return result


def submit_2d_review(
    store: WorkspaceStore,
    *,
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
    task_id: str | None = None,
    is_demo_simulated: bool = False,
) -> dict[str, Any]:
    """Record a 2D Seat A or Seat B blind review report."""
    with store.transaction() as conn:
        return submit_review_in_tx(
            store,
            conn,
            expected_scope="2d",
            expected_task_id=task_id,
            seat=seat,
            receipt_code=receipt_code,
            packet_sha256=packet_sha256,
            verdict=verdict,
            evidence=evidence,
            summary=summary,
            issues=issues,
            reviewer_label=reviewer_label,
            subject_rgba_sha256=subject_rgba_sha256,
            report_scope=report_scope,
            from_report=from_report,
            is_demo_simulated=is_demo_simulated,
        )


def adjudicate_task(store: WorkspaceStore, *, task_id: str) -> dict[str, Any]:
    """Adjudicate the active 2D candidate once both Seat A and Seat B reports arrive."""
    with store.transaction() as conn:
        task_row = _get_task_row(conn, task_id)
        cand = _get_active_candidate(conn, task_id)
        if cand is None:
            raise StateError("no_active_candidate", f"Task '{task_id}' has no active candidate.")
        if cand["status"] in ("signed_off", "delivered"):
            raise StateError(
                "candidate_already_signed_off",
                f"Candidate '{cand['candidate_id']}' is already {cand['status']}.",
            )
        existing_adj = (
            json.loads(cand["adjudication_json"]) if cand["adjudication_json"] else None
        )
        if isinstance(existing_adj, dict) and existing_adj.get("human_hold_resolution") is not None:
            raise StateError(
                "human_hold_already_resolved",
                (
                    f"Candidate '{cand['candidate_id']}' was explicitly rejected via resolve-hold; "
                    "cannot overwrite recorded human hold resolution by re-running adjudicate. "
                    "Register a revised candidate instead."
                ),
            )
        if cand["status"] not in ("registered", "in_review"):
            raise StateError(
                "candidate_already_adjudicated",
                (
                    f"Candidate '{cand['candidate_id']}' has already been adjudicated "
                    f"(status={cand['status']})."
                ),
            )

        # Re-verify stored candidate and baseline blobs + pixel diff right during adjudication.
        cand_path = _verify_candidate_blob(store, cand)
        baseline_path = _verify_task_baseline(store, task_row)
        edit_rect = _parse_edit_rect(task_row)
        protected_report: ProtectedRegionReport | None = None
        if baseline_path is not None and edit_rect is not None:
            protected_report, _ = compare_protected_region(baseline_path, cand_path, edit_rect)

        adjudication = evaluate_dual_adjudication(
            conn,
            scope="2d",
            target_id=cand["candidate_id"],
            protected_report=protected_report,
        )

        outcome = adjudication["outcome"]
        now = utc_now()
        reworks_used = int(cand["round_no"]) - 1
        max_reworks = int(task_row["max_reworks"])

        if outcome == "rejected":
            task_status = (
                "rework_limit_reached" if reworks_used >= max_reworks else "needs_revision"
            )
        elif outcome == "needs_human_check":
            task_status = "needs_human_check"
        else:
            task_status = "approved_for_signoff"

        conn.execute(
            """
            UPDATE candidates
            SET status = ?,
                protected_checked = ?,
                protected_total_pixels = ?,
                protected_changed_pixels = ?,
                inside_changed_pixels = ?,
                max_outside_delta = ?,
                outside_diff_bbox_json = ?,
                adjudication_json = ?,
                updated_at = ?
            WHERE candidate_id = ?
            """,
            (
                outcome,
                1 if protected_report is not None else 0,
                protected_report.protected_total_pixels if protected_report else None,
                protected_report.protected_changed_pixels if protected_report else None,
                protected_report.inside_changed_pixels if protected_report else None,
                protected_report.max_outside_delta if protected_report else None,
                json.dumps(list(protected_report.outside_diff_bbox))
                if (protected_report and protected_report.outside_diff_bbox)
                else None,
                json.dumps(adjudication, ensure_ascii=False),
                now,
                cand["candidate_id"],
            ),
        )
        conn.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?",
            (task_status, now, task_id),
        )

    return {
        "ok": True,
        "task_id": task_id,
        "candidate_id": cand["candidate_id"],
        "round_no": int(cand["round_no"]),
        "task_status": task_status,
        "adjudication": adjudication,
    }


def resolve_human_hold(
    store: WorkspaceStore,
    *,
    task_id: str,
    decision: str,
    reason: str,
) -> dict[str, Any]:
    """Explicitly resolve a `needs_human_check` hold (currently supports sending back to rework)."""
    clean_decision = decision.strip().lower()
    if clean_decision != "reject":
        raise ValidationError(
            "invalid_hold_decision",
            "Only '--decision reject' is permitted to return a held candidate to rework; "
            "approval requires a clean dual blind review pass.",
        )
    clean_reason = reason.strip()
    if not clean_reason:
        raise ValidationError("missing_reason", "A non-empty --reason is required.")

    with store.transaction() as conn:
        task_row = _get_task_row(conn, task_id)
        cand = _get_active_candidate(conn, task_id)
        if cand is None or cand["status"] != "needs_human_check":
            raise StateError(
                "not_in_human_hold",
                f"Task '{task_id}' does not have an active candidate in 'needs_human_check' status.",
            )
        reworks_used = int(cand["round_no"]) - 1
        max_reworks = int(task_row["max_reworks"])
        task_status = (
            "rework_limit_reached" if reworks_used >= max_reworks else "needs_revision"
        )
        now = utc_now()
        adjudication = json.loads(cand["adjudication_json"]) if cand["adjudication_json"] else {}
        adjudication["human_hold_resolution"] = {
            "decision": "reject",
            "reason": clean_reason,
            "resolved_at": now,
        }
        conn.execute(
            """
            UPDATE candidates
            SET status = 'rejected', adjudication_json = ?, updated_at = ?
            WHERE candidate_id = ?
            """,
            (json.dumps(adjudication, ensure_ascii=False), now, cand["candidate_id"]),
        )
        conn.execute(
            "UPDATE tasks SET status = ?, updated_at = ? WHERE task_id = ?",
            (task_status, now, task_id),
        )

    return {
        "ok": True,
        "task_id": task_id,
        "candidate_id": cand["candidate_id"],
        "status": "rejected",
        "task_status": task_status,
        "reason": clean_reason,
    }


def restore_task_candidate(
    store: WorkspaceStore,
    *,
    task_id: str,
    output_path: Path,
) -> dict[str, Any]:
    """Restore pixels outside edit_rect from the task's verified baseline onto the active candidate."""
    with store.readonly() as conn:
        task_row = _get_task_row(conn, task_id)
        cand = _get_active_candidate(conn, task_id)
        if cand is None:
            raise StateError("no_active_candidate", f"Task '{task_id}' has no active candidate.")
        edit_rect = _parse_edit_rect(task_row)
        if edit_rect is None or not task_row["baseline_relpath"]:
            raise StateError(
                "protected_region_not_configured",
                f"Task '{task_id}' requires both a baseline image and an edit-rect to restore protected pixels.",
            )
        baseline_path = _verify_task_baseline(store, task_row)
        cand_path = _verify_candidate_blob(store, cand)
        assert baseline_path is not None

        before_report, _ = compare_protected_region(baseline_path, cand_path, edit_rect)
        restored_digest, after_report = restore_outside_edit_rect(
            baseline_path,
            cand_path,
            edit_rect,
            output_path,
            forbidden_roots=(store.root,),
        )

    return {
        "ok": True,
        "task_id": task_id,
        "source_candidate_id": cand["candidate_id"],
        "source_round": int(cand["round_no"]),
        "output_filename": output_path.name,
        "restored_file_sha256": restored_digest.file_sha256,
        "restored_rgba_sha256": restored_digest.rgba_sha256,
        "dimensions": [restored_digest.width, restored_digest.height],
        "before_protected_changed_pixels": before_report.protected_changed_pixels,
        "after_protected_changed_pixels": after_report.protected_changed_pixels,
        "inside_changed_pixels": after_report.inside_changed_pixels,
        "next_step": (
            f"Register the restored PNG as a new candidate round and run a fresh dual blind review: "
            f"sfart candidate register --workspace {shlex.quote(store.workspace_arg)} "
            f"--task {shlex.quote(task_id)} --image <restored.png>"
        ),
    }


def _reverify_candidate_ready_for_signoff_or_delivery(
    store: WorkspaceStore,
    conn: sqlite3.Connection,
    task_row: sqlite3.Row,
    cand: sqlite3.Row,
) -> tuple[Path, ProtectedRegionReport | None]:
    """Re-verify stored blobs (candidate, baseline, all Seat B references), RGBA protected region, and dual reviews."""
    cand_path = _verify_candidate_blob(store, cand)
    baseline_path = _verify_task_baseline(store, task_row)
    _verify_task_references(store, task_row)
    edit_rect = _parse_edit_rect(task_row)

    protected_report: ProtectedRegionReport | None = None
    if baseline_path is not None:
        cand_digest = inspect_png(cand_path)
        if (
            cand_digest.width != int(task_row["baseline_width"])
            or cand_digest.height != int(task_row["baseline_height"])
        ):
            raise IntegrityError(
                "dimension_mismatch",
                "Candidate dimensions do not match baseline upon re-verification.",
            )
        if edit_rect is not None:
            protected_report, _ = compare_protected_region(baseline_path, cand_path, edit_rect)
            if not protected_report.passed:
                raise StateError(
                    "protected_region_violation",
                    (
                        f"Protected region has {protected_report.protected_changed_pixels} changed "
                        "pixel(s) outside edit-rect; sign-off and delivery are strictly forbidden."
                    ),
                    protected_report.to_dict(),
                )

    adjudication = evaluate_dual_adjudication(
        conn,
        scope="2d",
        target_id=cand["candidate_id"],
        protected_report=protected_report,
    )
    if adjudication["outcome"] != "approved_for_signoff":
        raise StateError(
            "reviews_not_approved",
            (
                f"Active candidate failed dual review re-verification "
                f"(outcome={adjudication['outcome']}, reasons={adjudication['reasons']})."
            ),
            adjudication,
        )
    return cand_path, protected_report


def reverify_approved_2d_concept(
    store: WorkspaceStore,
    conn: sqlite3.Connection,
    task_row: sqlite3.Row,
    cand: sqlite3.Row,
) -> Path:
    """Re-verify a real (non-demo) signed-off 2D concept art candidate, signoff record, baseline, references, and dual review."""
    signoff = conn.execute(
        "SELECT * FROM signoffs WHERE task_id = ? AND candidate_id = ?",
        (task_row["task_id"], cand["candidate_id"]),
    ).fetchone()
    if signoff is None:
        raise IntegrityError(
            "signoff_record_missing",
            "Missing sign-off record for approved 2D concept art candidate.",
        )
    if bool(signoff["is_demo_simulated"]):
        raise StateError(
            "demo_signoff_cannot_gate_real_3d",
            (
                "A demo-simulated 2D sign-off cannot be used as real 3D concept input. "
                "Complete a real 2D dual blind review and explicit author sign-off first."
            ),
        )
    sim_sub = conn.execute(
        """
        SELECT 1 FROM review_packets p
        JOIN review_submissions s ON s.packet_id = p.packet_id
        WHERE p.scope = '2d' AND p.target_id = ? AND p.status IN ('active', 'submitted')
          AND s.is_demo_simulated = 1
        LIMIT 1
        """,
        (cand["candidate_id"],),
    ).fetchone()
    if sim_sub is not None:
        raise StateError(
            "demo_signoff_cannot_gate_real_3d",
            "Demo-simulated 2D review opinions cannot gate real 3D workflows.",
        )
    if (
        signoff["candidate_file_sha256"] != cand["file_sha256"]
        or signoff["candidate_rgba_sha256"] != cand["rgba_sha256"]
    ):
        raise IntegrityError(
            "signoff_binding_mismatch",
            "2D concept art sign-off digest does not match active candidate.",
        )
    cand_path, _ = _reverify_candidate_ready_for_signoff_or_delivery(
        store, conn, task_row, cand
    )
    return cand_path


def signoff_task(
    store: WorkspaceStore,
    *,
    task_id: str,
    signer: str,
    confirmed: bool,
    candidate_sha256: str | None = None,
    note: str = "",
    is_demo_simulated: bool = False,
) -> dict[str, Any]:
    """Explicit author sign-off after dual blind review passes with 0 protected-region diff."""
    if not confirmed:
        raise ValidationError(
            "signoff_confirmation_required",
            "Explicit author sign-off requires --confirm.",
        )
    clean_signer = signer.strip()
    if not clean_signer:
        raise ValidationError("missing_signer", "--signer must be a non-empty label.")

    with store.transaction() as conn:
        task_row = _get_task_row(conn, task_id)
        cand = _get_active_candidate(conn, task_id)
        if cand is None:
            raise StateError("no_active_candidate", f"Task '{task_id}' has no active candidate.")
        if cand["status"] in ("signed_off", "delivered"):
            raise StateError(
                "already_signed_off",
                f"Task '{task_id}' active candidate is already {cand['status']}.",
            )
        if cand["status"] != "approved_for_signoff":
            raise StateError(
                "not_approved_for_signoff",
                (
                    f"Active candidate is in status '{cand['status']}'. "
                    "Only adjudicated 'approved_for_signoff' candidates can be signed off."
                ),
            )
        if candidate_sha256 is not None and candidate_sha256.strip():
            expected = candidate_sha256.strip().lower()
            if expected not in (cand["file_sha256"], cand["rgba_sha256"]):
                raise IntegrityError(
                    "candidate_hash_mismatch",
                    "Provided --candidate-sha256 does not match the active candidate.",
                )

        _reverify_candidate_ready_for_signoff_or_delivery(store, conn, task_row, cand)
        if not is_demo_simulated:
            sim_sub = conn.execute(
                """
                SELECT 1 FROM review_packets p
                JOIN review_submissions s ON s.packet_id = p.packet_id
                WHERE p.scope = '2d' AND p.target_id = ? AND p.status IN ('active', 'submitted')
                  AND s.is_demo_simulated = 1
                LIMIT 1
                """,
                (cand["candidate_id"],),
            ).fetchone()
            if sim_sub is not None:
                raise StateError(
                    "demo_reviews_cannot_be_signed_off",
                    "Demo-simulated review submissions cannot be signed off as a real production approval.",
                )

        now = utc_now()
        signoff_id = new_id("sgn")
        conn.execute(
            """
            INSERT INTO signoffs (
                signoff_id, task_id, candidate_id,
                candidate_file_sha256, candidate_rgba_sha256,
                signer, note, is_demo_simulated, signed_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                signoff_id,
                task_id,
                cand["candidate_id"],
                cand["file_sha256"],
                cand["rgba_sha256"],
                clean_signer,
                note.strip(),
                1 if is_demo_simulated else 0,
                now,
            ),
        )
        conn.execute(
            "UPDATE candidates SET status = 'signed_off', updated_at = ? WHERE candidate_id = ?",
            (now, cand["candidate_id"]),
        )
        conn.execute(
            "UPDATE tasks SET status = 'signed_off', updated_at = ? WHERE task_id = ?",
            (now, task_id),
        )

    return {
        "ok": True,
        "signoff_id": signoff_id,
        "task_id": task_id,
        "candidate_id": cand["candidate_id"],
        "round_no": int(cand["round_no"]),
        "candidate_file_sha256": cand["file_sha256"],
        "candidate_rgba_sha256": cand["rgba_sha256"],
        "signed_at": now,
        "is_demo_simulated": is_demo_simulated,
    }


def deliver_task(
    store: WorkspaceStore,
    *,
    task_id: str,
    out_dir: Path,
) -> dict[str, Any]:
    """Re-verify originals from disk and export a clean delivery bundle (asset + sanitized manifest).

    Exclusively claims/locks `out_dir` for the full duration of verification, writing, and commit
    so two concurrent delivery processes targeting the same empty directory cannot overwrite each
    other, follow symlinks, or delete external files.
    """
    with ExclusiveEmptyDirClaim(out_dir, label="delivery directory") as claim:
        with store.transaction() as conn:
            task_row = _get_task_row(conn, task_id)
            cand = _get_active_candidate(conn, task_id)
            if cand is None:
                raise StateError("no_active_candidate", f"Task '{task_id}' has no active candidate.")
            if cand["status"] not in ("signed_off", "delivered"):
                raise StateError(
                    "signoff_required_before_delivery",
                    (
                        f"Task '{task_id}' active candidate is in status '{cand['status']}'. "
                        "Explicit author sign-off is required before exporting delivery."
                    ),
                )

            signoff = conn.execute(
                "SELECT * FROM signoffs WHERE task_id = ? AND candidate_id = ?",
                (task_id, cand["candidate_id"]),
            ).fetchone()
            if signoff is None:
                raise IntegrityError(
                    "signoff_record_missing",
                    "Missing sign-off record for active candidate; refusing delivery.",
                )
            if (
                signoff["candidate_file_sha256"] != cand["file_sha256"]
                or signoff["candidate_rgba_sha256"] != cand["rgba_sha256"]
            ):
                raise IntegrityError(
                    "signoff_binding_mismatch",
                    "Sign-off digest does not match active candidate; refusing delivery.",
                )

            # Full pre-delivery original re-verification (blobs, dimensions, protected region, dual reviews).
            cand_path, protected_report = _reverify_candidate_ready_for_signoff_or_delivery(
                store, conn, task_row, cand
            )

            # Re-verify directory is still completely empty immediately before writing outputs.
            claim.verify_still_empty()

            # Write clean metadata-stripped final asset exclusively (O_CREAT | O_EXCL | O_NOFOLLOW)
            # and verify pixel-exact match from disk without following symlinks.
            stripped_bytes, expected_digest = render_stripped_png_bytes(cand_path)
            if expected_digest.rgba_sha256 != cand["rgba_sha256"]:
                raise IntegrityError(
                    "delivery_pixel_mismatch",
                    "Prepared delivery asset RGBA digest did not match approved candidate.",
                )
            claim.write_bytes_exclusive("final_asset.png", stripped_bytes)
            delivered_digest = inspect_png_bytes(
                claim.read_bytes_nofollow("final_asset.png"),
                label="final_asset.png",
            )
            if (
                delivered_digest.file_sha256 != expected_digest.file_sha256
                or delivered_digest.rgba_sha256 != cand["rgba_sha256"]
            ):
                raise IntegrityError(
                    "delivery_pixel_mismatch",
                    "Exported delivery asset RGBA digest did not match approved candidate.",
                )

            now = utc_now()
            sanitized_manifest: dict[str, Any] = {
                "schema_version": __version__,
                "tool": PACKAGE_NAME,
                "task_id": task_id,
                "approved_round": int(cand["round_no"]),
                "artifact_file": "final_asset.png",
                "artifact_file_sha256": delivered_digest.file_sha256,
                "artifact_rgba_sha256": delivered_digest.rgba_sha256,
                "dimensions": {
                    "width": delivered_digest.width,
                    "height": delivered_digest.height,
                },
                "protected_region_check": {
                    "checked": protected_report is not None,
                    "status": (
                        ("passed" if protected_report.passed else "failed")
                        if protected_report is not None
                        else "not_checked"
                    ),
                    "edit_rect": protected_report.edit_rect.to_dict() if protected_report else None,
                    "outside_changed_pixels": (
                        protected_report.protected_changed_pixels
                        if protected_report is not None
                        else None
                    ),
                },
                "review_protocol": {
                    "type": "dual_blind",
                    "isolation_claim": ISOLATION_CLAIM,
                    "seats_approved": ["A", "B"],
                },
                "signoff": {
                    "verified": True,
                    "signed_at": signoff["signed_at"],
                    "demo_simulated": bool(signoff["is_demo_simulated"]),
                },
                "delivered_at": now,
            }
            claim.write_text_exclusive(
                "manifest.json",
                json.dumps(sanitized_manifest, indent=2, ensure_ascii=False) + "\n",
            )
            manifest_sha = sha256_json(sanitized_manifest)

            delivery_id = new_id("dlv")
            conn.execute(
                """
                INSERT INTO deliveries (
                    delivery_id, task_id, candidate_id,
                    delivered_file_sha256, delivered_rgba_sha256,
                    manifest_sha256, delivered_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    delivery_id,
                    task_id,
                    cand["candidate_id"],
                    delivered_digest.file_sha256,
                    delivered_digest.rgba_sha256,
                    manifest_sha,
                    now,
                ),
            )
            conn.execute(
                "UPDATE candidates SET status = 'delivered', updated_at = ? WHERE candidate_id = ?",
                (now, cand["candidate_id"]),
            )
            conn.execute(
                "UPDATE tasks SET status = 'delivered', updated_at = ? WHERE task_id = ?",
                (now, task_id),
            )
        # SQLite transaction committed cleanly; finalize exclusive directory claim.
        claim.commit()

    return {
        "ok": True,
        "delivery_id": delivery_id,
        "task_id": task_id,
        "candidate_id": cand["candidate_id"],
        "files": ["final_asset.png", "manifest.json"],
        "artifact_file_sha256": delivered_digest.file_sha256,
        "artifact_rgba_sha256": delivered_digest.rgba_sha256,
        "manifest_sha256": manifest_sha,
    }


def _compute_next_step(
    store: WorkspaceStore,
    task_row: sqlite3.Row,
    cand: sqlite3.Row | None,
    seat_states: dict[str, dict[str, Any]],
    pending_gen_keys: list[str],
    awaiting_artifact_keys: list[str],
) -> dict[str, str]:
    ws_q = shlex.quote(store.workspace_arg)
    tid_q = shlex.quote(str(task_row["task_id"]))
    if awaiting_artifact_keys:
        key = awaiting_artifact_keys[0]
        key_q = shlex.quote(key)
        return {
            "action": "provide_generation_artifact",
            "summary": f"Generation key '{key}' has an uncertain receipt and is waiting for the original PNG artifact.",
            "command": f"sfart gen receipt --workspace {ws_q} --task {tid_q} --key {key_q} --status delivered --artifact <file.png>",
        }
    if pending_gen_keys:
        key = pending_gen_keys[0]
        key_q = shlex.quote(key)
        return {
            "action": "record_generation_receipt",
            "summary": (
                f"Generation key '{key}' is authorized and awaiting a final receipt "
                "(delivered with --artifact or failed) before registering a candidate or requesting a new key."
            ),
            "command": f"sfart gen receipt --workspace {ws_q} --task {tid_q} --key {key_q} --status delivered --artifact <file.png>",
        }
    if cand is None:
        return {
            "action": "register_candidate",
            "summary": "Register your first candidate PNG to begin Round 1.",
            "command": f"sfart candidate register --workspace {ws_q} --task {tid_q} --image <candidate.png>",
        }
    status = cand["status"]
    if status == "registered":
        return {
            "action": "export_review_packets",
            "summary": f"Export Seat A and Seat B anonymous blind review packets for round {cand['round_no']}.",
            "command": f"sfart review export --workspace {ws_q} --task {tid_q} --out <packets_dir>",
        }
    if status == "in_review":
        if not seat_states:
            return {
                "action": "export_review_packets",
                "summary": "Export blind review packets for Seat A and Seat B.",
                "command": f"sfart review export --workspace {ws_q} --task {tid_q} --out <packets_dir>",
            }
        missing = [s for s in ("A", "B") if seat_states.get(s, {}).get("status") != "submitted"]
        if missing:
            return {
                "action": "submit_missing_reviews",
                "summary": f"Waiting for review report(s) from Seat {', '.join(missing)}. You can resume anytime.",
                "command": f"sfart review submit --workspace {ws_q} --report <seat_{missing[0].lower()}_report.json>",
            }
        return {
            "action": "adjudicate",
            "summary": "Both Seat A and Seat B reports are received; run adjudication.",
            "command": f"sfart review adjudicate --workspace {ws_q} --task {tid_q}",
        }
    if status == "needs_human_check":
        return {
            "action": "inspect_and_resolve_hold",
            "summary": (
                "Adjudication paused for human check (seat disagreement, uncertainty, or missing evidence). "
                "Inspect both reports, then either resolve back to rework or submit a revised candidate."
            ),
            "command": f"sfart review resolve-hold --workspace {ws_q} --task {tid_q} --decision reject --reason \"<reason>\"",
        }
    if status == "rejected":
        reworks_used = int(cand["round_no"]) - 1
        max_reworks = int(task_row["max_reworks"])
        if reworks_used >= max_reworks:
            return {
                "action": "rework_limit_reached",
                "summary": f"Rework cap reached ({reworks_used}/{max_reworks}). Create a new task or adjust plan externally.",
                "command": f"sfart status --workspace {ws_q} --task {tid_q}",
            }
        if cand["protected_checked"] and int(cand["protected_changed_pixels"] or 0) > 0:
            return {
                "action": "restore_protected_region",
                "summary": (
                    f"Protected region had {cand['protected_changed_pixels']} out-of-bounds pixel change(s). "
                    "Restore outside edit-rect from baseline and register a new candidate round."
                ),
                "command": f"sfart restore --workspace {ws_q} --task {tid_q} --output <restored.png>",
            }
        return {
            "action": "register_revised_candidate",
            "summary": "Candidate was rejected. Prepare a revised PNG and register a new round.",
            "command": f"sfart candidate register --workspace {ws_q} --task {tid_q} --image <revised.png>",
        }
    if status == "approved_for_signoff":
        return {
            "action": "signoff",
            "summary": "Dual blind review passed with verified integrity; author explicit sign-off is required.",
            "command": f"sfart signoff --workspace {ws_q} --task {tid_q} --signer <your_label> --confirm",
        }
    if status == "signed_off":
        return {
            "action": "deliver",
            "summary": "Task is signed off. Export the clean delivery package (or optionally register a 3D GLB).",
            "command": f"sfart deliver --workspace {ws_q} --task {tid_q} --out <delivery_dir>",
        }
    return {
        "action": "completed_or_3d",
        "summary": "2D delivery exported. Optionally inspect and register a 3D GLB model for multi-view render review.",
        "command": f"sfart model register --workspace {ws_q} --task {tid_q} --glb <model.glb>",
    }


def get_task_status(store: WorkspaceStore, *, task_id: str | None = None) -> dict[str, Any]:
    """Inspect one task in detail or list all tasks in the workspace."""
    with store.readonly() as conn:
        if task_id is None:
            rows = conn.execute(
                "SELECT task_id, goal, status, max_reworks, max_generations, created_at, updated_at "
                "FROM tasks ORDER BY created_at ASC"
            ).fetchall()
            return {
                "ok": True,
                "task_count": len(rows),
                "tasks": [dict(r) for r in rows],
            }

        task_row = _get_task_row(conn, task_id)
        cand = _get_active_candidate(conn, task_id)
        total_rounds = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM candidates WHERE task_id = ?", (task_id,)
            ).fetchone()["cnt"]
        )

        seat_states: dict[str, dict[str, Any]] = {}
        active_cand_info: dict[str, Any] | None = None
        if cand is not None:
            pkts = conn.execute(
                """
                SELECT p.seat, p.status, p.export_batch, p.packet_sha256,
                       s.verdict, s.evidence_sufficient, s.evidence_issue,
                       s.submitted_at, s.is_demo_simulated
                FROM review_packets p
                LEFT JOIN review_submissions s ON s.packet_id = p.packet_id
                WHERE p.scope = '2d' AND p.target_id = ? AND p.status IN ('active', 'submitted')
                ORDER BY p.seat ASC
                """,
                (cand["candidate_id"],),
            ).fetchall()
            for p in pkts:
                seat_states[p["seat"]] = {
                    "status": p["status"],
                    "export_batch": p["export_batch"],
                    "verdict": p["verdict"],
                    "evidence_sufficient": (
                        bool(p["evidence_sufficient"])
                        if p["evidence_sufficient"] is not None
                        else None
                    ),
                    "evidence_issue": p["evidence_issue"],
                    "submitted_at": p["submitted_at"],
                    "is_demo_simulated": bool(p["is_demo_simulated"])
                    if p["is_demo_simulated"] is not None
                    else False,
                }

            active_cand_info = {
                "candidate_id": cand["candidate_id"],
                "round_no": int(cand["round_no"]),
                "status": cand["status"],
                "file_sha256": cand["file_sha256"],
                "rgba_sha256": cand["rgba_sha256"],
                "dimensions": [int(cand["width"]), int(cand["height"])],
                "protected_checked": bool(cand["protected_checked"]),
                "protected_changed_pixels": cand["protected_changed_pixels"],
                "inside_changed_pixels": cand["inside_changed_pixels"],
                "adjudication": json.loads(cand["adjudication_json"])
                if cand["adjudication_json"]
                else None,
                "reviews": seat_states,
            }

        gen_rows = conn.execute(
            "SELECT idempotency_key, status FROM generation_requests WHERE task_id = ? ORDER BY created_at ASC",
            (task_id,),
        ).fetchall()
        pending_gen_keys = [r["idempotency_key"] for r in gen_rows if r["status"] == "authorized"]
        awaiting_artifact_keys = [
            r["idempotency_key"] for r in gen_rows if r["status"] == "awaiting_artifact"
        ]

        model_rows = conn.execute(
            "SELECT model_id, structure_status, approval_status FROM model_assets WHERE task_id = ?",
            (task_id,),
        ).fetchall()

        reworks_used = max(0, total_rounds - 1)
        next_step = _compute_next_step(
            store, task_row, cand, seat_states, pending_gen_keys, awaiting_artifact_keys
        )

        return {
            "ok": True,
            "task_id": task_row["task_id"],
            "goal": task_row["goal"],
            "status": task_row["status"],
            "isolation_claim": ISOLATION_CLAIM,
            "reworks_used": reworks_used,
            "max_reworks": int(task_row["max_reworks"]),
            "generations_used": len(gen_rows),
            "max_generations": int(task_row["max_generations"]),
            "authorized_generation_keys": pending_gen_keys,
            "awaiting_artifact_keys": awaiting_artifact_keys,
            "has_baseline": bool(task_row["baseline_relpath"]),
            "edit_rect": json.loads(task_row["edit_rect_json"])
            if task_row["edit_rect_json"]
            else None,
            "active_candidate": active_cand_info,
            "models_3d": [dict(m) for m in model_rows],
            "next_step": next_step,
        }
