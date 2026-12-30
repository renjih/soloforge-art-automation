"""Post-2D-approval 3D model registration, per-view rendered PNG dual blind review, and sign-off."""

from __future__ import annotations

import contextlib
import json
import shlex
import sqlite3
from pathlib import Path
from typing import Any

from sfart import ISOLATION_CLAIM
from sfart.db import WorkspaceStore, new_id, utc_now, validate_identifier
from sfart.errors import IntegrityError, StateError, ValidationError
from sfart.fs import ExclusiveEmptyDirClaim
from sfart.glb import GLB_APPROVAL_DISCLAIMER, inspect_glb, read_and_inspect_glb
from sfart.imaging import inspect_png, read_and_inspect_png
from sfart.review import (
    evaluate_dual_adjudication,
    export_blind_packets_in_tx,
    submit_review_in_tx,
)
from sfart.workflow import reverify_approved_2d_concept

_RENDER_BLOCKING_STATUSES = frozenset({"registered", "in_review", "approved_for_signoff"})
_RENDER_REPLACEABLE_STATUSES = frozenset({"rejected", "needs_human_check"})


def _get_task_and_approved_concept(
    conn: sqlite3.Connection, task_id: str
) -> tuple[sqlite3.Row, sqlite3.Row]:
    task_row = conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
    if task_row is None:
        raise ValidationError("task_not_found", f"Task '{task_id}' does not exist.")
    if task_row["status"] not in ("signed_off", "delivered"):
        raise StateError(
            "concept_art_not_approved",
            (
                f"Task '{task_id}' 2D concept art must be explicitly signed off before "
                f"registering or reviewing 3D GLB assets (current status={task_row['status']})."
            ),
        )
    cand = conn.execute(
        "SELECT * FROM candidates WHERE task_id = ? AND is_active = 1 AND status IN ('signed_off', 'delivered')",
        (task_id,),
    ).fetchone()
    if cand is None:
        raise IntegrityError(
            "approved_concept_missing",
            "Signed-off 2D concept art candidate record is missing.",
        )
    return task_row, cand


def _get_model_row(conn: sqlite3.Connection, task_id: str, model_id: str) -> sqlite3.Row:
    row = conn.execute(
        "SELECT * FROM model_assets WHERE task_id = ? AND model_id = ?",
        (task_id, model_id),
    ).fetchone()
    if row is None:
        raise ValidationError(
            "model_not_found",
            f"3D model '{model_id}' not found on task '{task_id}'.",
        )
    return row


def _recompute_model_status(conn: sqlite3.Connection, model_id: str, now: str) -> str:
    current = conn.execute(
        "SELECT approval_status FROM model_assets WHERE model_id = ?",
        (model_id,),
    ).fetchone()
    if current is not None and current["approval_status"] == "signed_off":
        raise StateError(
            "model_already_signed_off",
            f"Model '{model_id}' is already signed off and immutable.",
        )

    renders = conn.execute(
        "SELECT status FROM model_renders WHERE model_id = ? AND is_active = 1",
        (model_id,),
    ).fetchall()
    if not renders:
        new_status = "awaiting_renders"
    else:
        statuses = {r["status"] for r in renders}
        if "rejected" in statuses:
            new_status = "needs_revision"
        elif "needs_human_check" in statuses:
            new_status = "needs_human_check"
        elif statuses == {"approved_for_signoff"}:
            new_status = "ready_for_signoff"
        else:
            new_status = "in_review"

    conn.execute(
        "UPDATE model_assets SET approval_status = ?, updated_at = ? WHERE model_id = ?",
        (new_status, now, model_id),
    )
    return new_status


def register_model(
    store: WorkspaceStore,
    *,
    task_id: str,
    glb_path: Path,
    model_id: str | None = None,
) -> dict[str, Any]:
    """Validate a self-contained GLB after 2D concept approval and register its summary."""
    glb_bytes, inspection = read_and_inspect_glb(glb_path)
    if not inspection.valid or glb_bytes is None:
        if inspection.structure_status == "unsupported":
            raise IntegrityError(
                "glb_unsupported",
                (
                    "GLB uses features outside the limited read-only precheck scope "
                    "(such as sparse accessors or compression extensions) and cannot be registered."
                ),
                inspection.to_dict(),
            )
        raise IntegrityError(
            "glb_corrupted",
            (
                "GLB structural precheck failed; corrupted, incomplete, or non-self-contained "
                "GLB files cannot be registered or marked passed."
            ),
            inspection.to_dict(),
        )

    final_model_id = (
        validate_identifier(model_id, "model_id") if model_id is not None else new_id("mdl")
    )

    with store.transaction() as conn:
        task_row, approved_concept = _get_task_and_approved_concept(conn, task_id)
        reverify_approved_2d_concept(store, conn, task_row, approved_concept)
        exists = conn.execute(
            "SELECT 1 FROM model_assets WHERE model_id = ?", (final_model_id,)
        ).fetchone()
        if exists is not None:
            raise StateError("model_already_exists", f"Model '{final_model_id}' already exists.")

        blob_rel, blob_sha = store.store_verified_bytes(
            glb_bytes, "glb", expected_sha256=inspection.file_sha256
        )
        if blob_sha != inspection.file_sha256:
            raise IntegrityError("glb_copy_mismatch", "Stored GLB blob digest differed from inspected file.")

        now = utc_now()
        conn.execute(
            """
            INSERT INTO model_assets (
                model_id, task_id, blob_relpath, file_sha256, byte_length,
                structure_status, approval_status, summary_json,
                unverified_items_json, signoff_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 'valid_structure', 'awaiting_renders', ?, ?, NULL, ?, ?)
            """,
            (
                final_model_id,
                task_id,
                blob_rel,
                blob_sha,
                inspection.byte_length,
                json.dumps(inspection.summary, ensure_ascii=False),
                json.dumps(inspection.unverified_items, ensure_ascii=False),
                now,
                now,
            ),
        )

    return {
        "ok": True,
        "task_id": task_id,
        "model_id": final_model_id,
        "file_sha256": blob_sha,
        "byte_length": inspection.byte_length,
        "structure_status": "valid_structure",
        "approval_status": "awaiting_renders",
        "art_approval_status": "not_evaluated_requires_render_blind_review",
        "summary": inspection.summary,
        "unverified_items": inspection.unverified_items,
        "disclaimer": GLB_APPROVAL_DISCLAIMER,
        "next_step": (
            f"Add actual rendered PNG views one by one for dual blind review: "
            f"sfart model render-add --workspace {shlex.quote(store.workspace_arg)} "
            f"--task {shlex.quote(task_id)} --model-id {shlex.quote(final_model_id)} "
            f"--view front --image <render.png>"
        ),
    }


def add_model_render(
    store: WorkspaceStore,
    *,
    task_id: str,
    model_id: str,
    view_name: str,
    image_path: Path,
) -> dict[str, Any]:
    """Register one actual rendered PNG view for dual blind review."""
    clean_view = validate_identifier(view_name, "view_name")
    render_bytes, digest = read_and_inspect_png(image_path)

    with store.transaction() as conn:
        task_row, approved_concept = _get_task_and_approved_concept(conn, task_id)
        model_row = _get_model_row(conn, task_id, model_id)
        if model_row["approval_status"] == "signed_off":
            raise StateError(
                "model_already_signed_off",
                f"Model '{model_id}' is already signed off.",
            )
        reverify_approved_2d_concept(store, conn, task_row, approved_concept)

        active = conn.execute(
            "SELECT * FROM model_renders WHERE model_id = ? AND view_name = ? AND is_active = 1",
            (model_id, clean_view),
        ).fetchone()
        if active is not None:
            if active["status"] in _RENDER_BLOCKING_STATUSES:
                raise StateError(
                    "active_render_exists",
                    (
                        f"View '{clean_view}' already has active render '{active['render_id']}' "
                        f"(round {active['round_no']}, status={active['status']})."
                    ),
                )
            if active["status"] not in _RENDER_REPLACEABLE_STATUSES:
                raise StateError(
                    "invalid_render_state",
                    f"Cannot replace view '{clean_view}' render in status '{active['status']}'.",
                )

        prior_same = conn.execute(
            """
            SELECT render_id, view_name, round_no, status FROM model_renders
            WHERE model_id = ? AND (rgba_sha256 = ? OR file_sha256 = ?)
            LIMIT 1
            """,
            (model_id, digest.rgba_sha256, digest.file_sha256),
        ).fetchone()
        if prior_same is not None:
            if prior_same["view_name"] == clean_view:
                raise StateError(
                    "duplicate_render_content",
                    f"View '{clean_view}' already recorded identical render pixels in round {prior_same['round_no']}.",
                    {
                        "matched_view": prior_same["view_name"],
                        "matched_render_id": prior_same["render_id"],
                        "matched_round": prior_same["round_no"],
                    },
                )
            raise StateError(
                "duplicate_render_across_views",
                (
                    f"Refusing to reuse identical render pixels under a different view name '{clean_view}': "
                    f"this image was already registered for view '{prior_same['view_name']}' "
                    f"(round {prior_same['round_no']}, render '{prior_same['render_id']}'). "
                    "Provide a distinct rendered PNG for each view."
                ),
                {
                    "requested_view": clean_view,
                    "matched_view": prior_same["view_name"],
                    "matched_render_id": prior_same["render_id"],
                    "matched_round": prior_same["round_no"],
                },
            )

        max_round = int(
            conn.execute(
                "SELECT COALESCE(MAX(round_no), 0) AS mr FROM model_renders WHERE model_id = ? AND view_name = ?",
                (model_id, clean_view),
            ).fetchone()["mr"]
        )
        next_round = max_round + 1
        blob_rel, blob_sha = store.store_verified_bytes(
            render_bytes, "png", expected_sha256=digest.file_sha256
        )
        if blob_sha != digest.file_sha256:
            raise IntegrityError(
                "source_file_changed",
                "Render PNG digest mismatch between inspection and blob storage.",
            )
        now = utc_now()

        if active is not None:
            conn.execute(
                "UPDATE model_renders SET is_active = 0, status = 'superseded', updated_at = ? WHERE render_id = ?",
                (now, active["render_id"]),
            )
            conn.execute(
                """
                UPDATE review_packets
                SET status = 'expired'
                WHERE scope = '3d_render' AND target_id = ? AND status IN ('active', 'submitted')
                """,
                (active["render_id"],),
            )

        render_id = new_id("rnd")
        conn.execute(
            """
            INSERT INTO model_renders (
                render_id, model_id, task_id, view_name, round_no, is_active, status,
                blob_relpath, file_sha256, rgba_sha256, width, height,
                adjudication_json, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, 1, 'registered', ?, ?, ?, ?, ?, NULL, ?, ?)
            """,
            (
                render_id,
                model_id,
                task_id,
                clean_view,
                next_round,
                blob_rel,
                blob_sha,
                digest.rgba_sha256,
                digest.width,
                digest.height,
                now,
                now,
            ),
        )
        model_status = _recompute_model_status(conn, model_id, now)

    return {
        "ok": True,
        "task_id": task_id,
        "model_id": model_id,
        "render_id": render_id,
        "view_name": clean_view,
        "round_no": next_round,
        "file_sha256": blob_sha,
        "rgba_sha256": digest.rgba_sha256,
        "dimensions": [digest.width, digest.height],
        "model_approval_status": model_status,
    }


def export_render_review_packets(
    store: WorkspaceStore,
    *,
    task_id: str,
    model_id: str,
    view_name: str,
    out_dir: Path,
    reissue: bool = False,
) -> dict[str, Any]:
    """Export Seat A and Seat B blind review packets for one rendered 3D PNG view."""
    clean_view = validate_identifier(view_name, "view_name")
    with contextlib.ExitStack() as claim_stack:
        dir_claim: ExclusiveEmptyDirClaim | None = None
        with store.transaction() as conn:
            task_row, approved_concept = _get_task_and_approved_concept(conn, task_id)
            model_row = _get_model_row(conn, task_id, model_id)
            if model_row["approval_status"] == "signed_off":
                raise StateError(
                    "model_already_signed_off",
                    f"Model '{model_id}' is already signed off and immutable.",
                )
            reverify_approved_2d_concept(store, conn, task_row, approved_concept)
            render = conn.execute(
                "SELECT * FROM model_renders WHERE model_id = ? AND view_name = ? AND is_active = 1",
                (model_id, clean_view),
            ).fetchone()
            if render is None:
                raise ValidationError(
                    "render_view_not_found",
                    f"No active rendered PNG found for model '{model_id}' view '{clean_view}'.",
                )
            if render["status"] not in ("registered", "in_review"):
                raise StateError(
                    "render_not_open_for_review",
                    f"Render '{render['render_id']}' is in status '{render['status']}'.",
                )

            # Enforce at most one render view actively in review per model at a time.
            other_in_review = conn.execute(
                """
                SELECT render_id, view_name, round_no, status
                FROM model_renders
                WHERE model_id = ? AND is_active = 1 AND render_id != ? AND status = 'in_review'
                ORDER BY created_at ASC
                LIMIT 1
                """,
                (model_id, render["render_id"]),
            ).fetchone()
            if other_in_review is not None:
                raise StateError(
                    "another_render_in_review",
                    (
                        f"Model '{model_id}' already has view '{other_in_review['view_name']}' "
                        f"(render '{other_in_review['render_id']}', round {other_in_review['round_no']}) "
                        "currently dispatched for review. Adjudicate that view before exporting packets for another view."
                    ),
                    {
                        "blocking_view": other_in_review["view_name"],
                        "blocking_render_id": other_in_review["render_id"],
                        "requested_view": clean_view,
                    },
                )

            # Seat B receives the approved 2D concept art PNG as an anonymous metadata-stripped reference.
            seat_b_refs = [
                {
                    "relpath": approved_concept["blob_relpath"],
                    "file_sha256": approved_concept["file_sha256"],
                    "rgba_sha256": approved_concept["rgba_sha256"],
                }
            ]
            seat_b_reqs = list(json.loads(task_row["requirements_json"]))
            seat_b_reqs.append(
                f"3D rendered view '{clean_view}': verify silhouette, proportions, surface cleanliness, "
                "and hands/fine details against the approved 2D concept reference."
            )
            questions = [
                "Inspect this rendered view for silhouette clarity, geometry artifacts, and surface cleanliness.",
                "Check fine details (such as hands, joints, trim, or focal marks if visible) for distortions.",
                "Provide concrete visual observations supporting your verdict.",
            ]

            result = export_blind_packets_in_tx(
                store,
                conn,
                scope="3d_render",
                task_id=task_id,
                target_id=render["render_id"],
                target_blob_relpath=render["blob_relpath"],
                target_file_sha256=render["file_sha256"],
                target_rgba_sha256=render["rgba_sha256"],
                out_dir=out_dir,
                neutral_questions=questions,
                reference_blobs=seat_b_refs,
                neutral_requirements=seat_b_reqs,
                reissue=reissue,
                claim_stack=claim_stack,
            )
            dir_claim = result.pop("_dir_claim", None)
            now = utc_now()
            conn.execute(
                "UPDATE model_renders SET status = 'in_review', updated_at = ? WHERE render_id = ?",
                (now, render["render_id"]),
            )
            _recompute_model_status(conn, model_id, now)
        # SQLite transaction committed cleanly; finalize exclusive directory outputs.
        if dir_claim is not None:
            dir_claim.commit()

    result["ok"] = True
    result["model_id"] = model_id
    result["view_name"] = clean_view
    result["round_no"] = int(render["round_no"])
    return result


def submit_render_review(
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
) -> dict[str, Any]:
    """Submit a Seat A or Seat B blind review report for a 3D rendered PNG view."""
    with store.transaction() as conn:
        return submit_review_in_tx(
            store,
            conn,
            expected_scope="3d_render",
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
            is_demo_simulated=False,
        )


def adjudicate_render(
    store: WorkspaceStore,
    *,
    task_id: str,
    model_id: str,
    view_name: str,
) -> dict[str, Any]:
    """Adjudicate dual blind review for a single 3D rendered PNG view."""
    clean_view = validate_identifier(view_name, "view_name")
    with store.transaction() as conn:
        task_row, approved_concept = _get_task_and_approved_concept(conn, task_id)
        model_row = _get_model_row(conn, task_id, model_id)
        if model_row["approval_status"] == "signed_off":
            raise StateError(
                "model_already_signed_off",
                f"Model '{model_id}' is already signed off and immutable; cannot re-adjudicate renders.",
            )
        reverify_approved_2d_concept(store, conn, task_row, approved_concept)
        render = conn.execute(
            "SELECT * FROM model_renders WHERE model_id = ? AND view_name = ? AND is_active = 1",
            (model_id, clean_view),
        ).fetchone()
        if render is None:
            raise ValidationError(
                "render_view_not_found",
                f"No active render found for model '{model_id}' view '{clean_view}'.",
            )
        if render["status"] not in ("registered", "in_review"):
            raise StateError(
                "render_already_adjudicated",
                (
                    f"Render '{render['render_id']}' for view '{clean_view}' has already been "
                    f"adjudicated (status={render['status']})."
                ),
            )

        # Re-verify render PNG blob.
        render_path = store.verify_blob(render["blob_relpath"], render["file_sha256"])
        digest = inspect_png(render_path)
        if digest.rgba_sha256 != render["rgba_sha256"]:
            raise IntegrityError("render_rgba_tampered", "Stored render PNG RGBA digest mismatch.")

        adjudication = evaluate_dual_adjudication(
            conn,
            scope="3d_render",
            target_id=render["render_id"],
            protected_report=None,
        )
        now = utc_now()
        conn.execute(
            """
            UPDATE model_renders
            SET status = ?, adjudication_json = ?, updated_at = ?
            WHERE render_id = ?
            """,
            (adjudication["outcome"], json.dumps(adjudication, ensure_ascii=False), now, render["render_id"]),
        )
        model_status = _recompute_model_status(conn, model_id, now)

    return {
        "ok": True,
        "task_id": task_id,
        "model_id": model_id,
        "view_name": clean_view,
        "render_id": render["render_id"],
        "adjudication": adjudication,
        "model_approval_status": model_status,
    }


def signoff_model(
    store: WorkspaceStore,
    *,
    task_id: str,
    model_id: str,
    signer: str,
    confirmed: bool,
    ack_unverified: bool,
    note: str = "",
) -> dict[str, Any]:
    """Sign off a 3D model ONLY after GLB re-verification and all rendered views pass dual blind review."""
    if not confirmed:
        raise ValidationError("signoff_confirmation_required", "3D model sign-off requires --confirm.")
    if not ack_unverified:
        raise ValidationError(
            "unverified_items_ack_required",
            (
                "3D model sign-off requires --ack-unverified to explicitly acknowledge items "
                "not verified by offline GLB structural checks (such as runtime lighting/rigging)."
            ),
        )
    clean_signer = signer.strip()
    if not clean_signer:
        raise ValidationError("missing_signer", "--signer must be non-empty.")

    with store.transaction() as conn:
        task_row, approved_concept = _get_task_and_approved_concept(conn, task_id)
        model_row = _get_model_row(conn, task_id, model_id)
        if model_row["approval_status"] == "signed_off":
            raise StateError("model_already_signed_off", f"Model '{model_id}' is already signed off.")

        # 1. Re-verify approved 2D concept art (signoff record, blob, baseline/protected region, dual review).
        reverify_approved_2d_concept(store, conn, task_row, approved_concept)

        # 2. Re-verify GLB file integrity and limited structural precheck from disk.
        glb_blob_path = store.verify_blob(model_row["blob_relpath"], model_row["file_sha256"])
        if glb_blob_path.stat().st_size != int(model_row["byte_length"]):
            raise IntegrityError(
                "glb_reverification_failed",
                "Stored GLB byte length no longer matches recorded metadata.",
            )
        glb_check = inspect_glb(glb_blob_path)
        if not glb_check.valid:
            err_code = (
                "glb_unsupported"
                if glb_check.structure_status == "unsupported"
                else "glb_reverification_failed"
            )
            raise IntegrityError(
                err_code,
                "Stored GLB failed structural precheck re-verification; cannot sign off.",
                glb_check.to_dict(),
            )
        if glb_check.file_sha256 != model_row["file_sha256"]:
            raise IntegrityError(
                "glb_reverification_failed",
                "Stored GLB checksum changed during re-verification; cannot sign off.",
            )

        # 3. Re-verify all active 3D render PNGs, distinct pixels across views, and dual reviews.
        renders = conn.execute(
            "SELECT * FROM model_renders WHERE model_id = ? AND is_active = 1 ORDER BY view_name ASC",
            (model_id,),
        ).fetchall()
        if not renders:
            raise StateError(
                "no_renders_reviewed",
                (
                    "Cannot sign off 3D model without actual rendered PNG views passing dual blind review. "
                    "GLB structural readability alone is never art approval."
                ),
            )

        not_ready: list[dict[str, str]] = []
        seen_rgba: dict[str, str] = {}
        for rnd in renders:
            if rnd["status"] != "approved_for_signoff":
                not_ready.append({"view_name": rnd["view_name"], "status": rnd["status"]})
                continue
            rpath = store.verify_blob(rnd["blob_relpath"], rnd["file_sha256"])
            rdigest = inspect_png(rpath)
            if rdigest.rgba_sha256 != rnd["rgba_sha256"]:
                raise IntegrityError(
                    "render_rgba_tampered",
                    f"Stored render PNG for view '{rnd['view_name']}' failed RGBA re-verification.",
                )
            if rdigest.width != int(rnd["width"]) or rdigest.height != int(rnd["height"]):
                raise IntegrityError(
                    "render_dimensions_tampered",
                    f"Stored render PNG dimensions for view '{rnd['view_name']}' failed re-verification.",
                )
            prior_view = seen_rgba.get(rdigest.rgba_sha256)
            if prior_view is not None:
                raise IntegrityError(
                    "duplicate_render_across_views",
                    (
                        f"Views '{prior_view}' and '{rnd['view_name']}' share identical render pixels; "
                        "cannot sign off duplicate views."
                    ),
                )
            seen_rgba[rdigest.rgba_sha256] = rnd["view_name"]
            adj = evaluate_dual_adjudication(conn, scope="3d_render", target_id=rnd["render_id"])
            if adj["outcome"] != "approved_for_signoff":
                not_ready.append({"view_name": rnd["view_name"], "status": adj["outcome"]})

        if not_ready:
            raise StateError(
                "renders_not_all_approved",
                "All registered 3D render views must pass dual blind review before model sign-off.",
                {"unapproved_views": not_ready},
            )

        now = utc_now()
        unverified = json.loads(model_row["unverified_items_json"])
        signoff_record = {
            "signer": clean_signer,
            "note": note.strip(),
            "acknowledged_unverified_item_ids": [item["id"] for item in unverified],
            "approved_views": [r["view_name"] for r in renders],
            "signed_at": now,
        }
        conn.execute(
            """
            UPDATE model_assets
            SET approval_status = 'signed_off', signoff_json = ?, updated_at = ?
            WHERE model_id = ?
            """,
            (json.dumps(signoff_record, ensure_ascii=False), now, model_id),
        )

    return {
        "ok": True,
        "task_id": task_id,
        "model_id": model_id,
        "approval_status": "signed_off",
        "isolation_claim": ISOLATION_CLAIM,
        "signoff": signoff_record,
        "unverified_items": unverified,
    }


def get_model_status(
    store: WorkspaceStore,
    *,
    task_id: str,
    model_id: str | None = None,
) -> dict[str, Any]:
    """Return status, summary, render reviews, and explicit unverified items for 3D model(s)."""
    with store.readonly() as conn:
        task_row = conn.execute(
            "SELECT task_id, status FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if task_row is None:
            raise ValidationError("task_not_found", f"Task '{task_id}' does not exist.")

        if model_id is None:
            rows = conn.execute(
                "SELECT model_id, file_sha256, structure_status, approval_status, created_at "
                "FROM model_assets WHERE task_id = ? ORDER BY created_at ASC",
                (task_id,),
            ).fetchall()
            return {
                "ok": True,
                "task_id": task_id,
                "concept_art_status": task_row["status"],
                "models": [dict(r) for r in rows],
            }

        model_row = _get_model_row(conn, task_id, model_id)
        renders = conn.execute(
            "SELECT * FROM model_renders WHERE model_id = ? AND is_active = 1 ORDER BY view_name ASC",
            (model_id,),
        ).fetchall()
        render_list: list[dict[str, Any]] = []
        for r in renders:
            pkts = conn.execute(
                """
                SELECT p.seat, p.status, s.verdict, s.evidence_sufficient
                FROM review_packets p
                LEFT JOIN review_submissions s ON s.packet_id = p.packet_id
                WHERE p.scope = '3d_render' AND p.target_id = ? AND p.status IN ('active', 'submitted')
                ORDER BY p.seat ASC
                """,
                (r["render_id"],),
            ).fetchall()
            render_list.append(
                {
                    "render_id": r["render_id"],
                    "view_name": r["view_name"],
                    "round_no": int(r["round_no"]),
                    "status": r["status"],
                    "file_sha256": r["file_sha256"],
                    "rgba_sha256": r["rgba_sha256"],
                    "dimensions": [int(r["width"]), int(r["height"])],
                    "seats": {
                        p["seat"]: {
                            "status": p["status"],
                            "verdict": p["verdict"],
                            "evidence_sufficient": (
                                bool(p["evidence_sufficient"])
                                if p["evidence_sufficient"] is not None
                                else None
                            ),
                        }
                        for p in pkts
                    },
                }
            )

    return {
        "ok": True,
        "task_id": task_id,
        "model_id": model_row["model_id"],
        "file_sha256": model_row["file_sha256"],
        "byte_length": int(model_row["byte_length"]),
        "structure_status": model_row["structure_status"],
        "approval_status": model_row["approval_status"],
        "summary": json.loads(model_row["summary_json"]),
        "unverified_items": json.loads(model_row["unverified_items_json"]),
        "disclaimer": GLB_APPROVAL_DISCLAIMER,
        "renders": render_list,
        "signoff": json.loads(model_row["signoff_json"]) if model_row["signoff_json"] else None,
    }
