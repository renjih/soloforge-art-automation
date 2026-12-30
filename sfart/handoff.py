"""Offline replayable generation handoff (stable keys, input fingerprints, budgets, uncertain receipts)."""

from __future__ import annotations

import json
import shlex
from pathlib import Path
from typing import Any

from sfart.db import WorkspaceStore, new_id, sha256_file, sha256_json, utc_now, validate_identifier
from sfart.errors import IntegrityError, StateError, ValidationError
from sfart.imaging import read_and_inspect_png

_IN_REVIEW_CANDIDATE_STATUSES = frozenset(
    {"registered", "in_review", "needs_human_check", "approved_for_signoff"}
)


def _compute_input_fingerprint(
    *,
    task_id: str,
    prompt: str,
    params: dict[str, Any],
    tool_hint: str,
    input_file_sha256s: list[str],
    baseline_file_sha256: str | None,
    edit_rect: dict[str, Any] | None,
) -> str:
    return sha256_json(
        {
            "task_id": task_id,
            "prompt": prompt,
            "params": params,
            "tool_hint": tool_hint,
            "input_file_sha256s": input_file_sha256s,
            "baseline_file_sha256": baseline_file_sha256,
            "edit_rect": edit_rect,
        }
    )


def request_generation(
    store: WorkspaceStore,
    *,
    task_id: str,
    idempotency_key: str,
    prompt: str,
    input_files: list[Path] | None = None,
    params: dict[str, Any] | None = None,
    tool_hint: str = "",
) -> dict[str, Any]:
    """Create or idempotently replay an offline generation authorization ticket.

    No network or paid API call is made; this enforces stable keys, input
    fingerprints, authorization caps, and in-review / unresolved-receipt stops.
    """
    clean_key = validate_identifier(idempotency_key, "idempotency_key")
    clean_prompt = prompt.strip()
    if not clean_prompt:
        raise ValidationError("missing_prompt", "--prompt must be a non-empty string.")
    clean_params = params if params is not None else {}
    if not isinstance(clean_params, dict):
        raise ValidationError("invalid_params", "--params-json must decode to a JSON object.")
    clean_tool = tool_hint.strip()

    input_hashes: list[str] = []
    for path in input_files or []:
        if not path.is_file():
            raise ValidationError("input_file_missing", f"Input file not found: {path.name}")
        input_hashes.append(sha256_file(path))

    with store.transaction() as conn:
        task_row = conn.execute(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if task_row is None:
            raise ValidationError("task_not_found", f"Task '{task_id}' does not exist.")

        edit_rect = json.loads(task_row["edit_rect_json"]) if task_row["edit_rect_json"] else None
        fingerprint = _compute_input_fingerprint(
            task_id=task_id,
            prompt=clean_prompt,
            params=clean_params,
            tool_hint=clean_tool,
            input_file_sha256s=input_hashes,
            baseline_file_sha256=task_row["baseline_file_sha256"],
            edit_rect=edit_rect,
        )

        existing = conn.execute(
            "SELECT * FROM generation_requests WHERE task_id = ? AND idempotency_key = ?",
            (task_id, clean_key),
        ).fetchone()
        used_count = int(
            conn.execute(
                "SELECT COUNT(*) AS cnt FROM generation_requests WHERE task_id = ?",
                (task_id,),
            ).fetchone()["cnt"]
        )
        max_gen = int(task_row["max_generations"])

        if existing is not None:
            if existing["input_fingerprint"] == fingerprint:
                return {
                    "ok": True,
                    "idempotent_replay": True,
                    "request_id": existing["request_id"],
                    "task_id": task_id,
                    "idempotency_key": clean_key,
                    "input_fingerprint": fingerprint,
                    "status": existing["status"],
                    "generations_used": used_count,
                    "max_generations": max_gen,
                    "budget_charged": False,
                }
            raise IntegrityError(
                "input_fingerprint_mismatch",
                (
                    f"Generation key '{clean_key}' already exists with a different input fingerprint. "
                    "Refusing to mutate inputs under an existing idempotency key; choose a new key."
                ),
                {
                    "idempotency_key": clean_key,
                    "existing_fingerprint": existing["input_fingerprint"],
                    "submitted_fingerprint": fingerprint,
                },
            )

        # New key: enforce all stop gates before allocating budget.
        if task_row["status"] in ("signed_off", "delivered"):
            raise StateError(
                "task_already_closed",
                f"Task '{task_id}' is already {task_row['status']}; cannot authorize new generation.",
            )
        if task_row["status"] == "rework_limit_reached":
            raise StateError(
                "rework_limit_reached",
                f"Task '{task_id}' has reached its rework limit; stopping generation.",
            )

        active_cand = conn.execute(
            "SELECT candidate_id, round_no, status FROM candidates WHERE task_id = ? AND is_active = 1",
            (task_id,),
        ).fetchone()
        if active_cand is not None and active_cand["status"] in _IN_REVIEW_CANDIDATE_STATUSES:
            raise StateError(
                "task_in_review",
                (
                    f"Stopping generation request: task '{task_id}' currently has active candidate "
                    f"'{active_cand['candidate_id']}' (round {active_cand['round_no']}, "
                    f"status={active_cand['status']}). Complete review before requesting another generation."
                ),
                {
                    "active_candidate_id": active_cand["candidate_id"],
                    "candidate_status": active_cand["status"],
                },
            )

        open_requests = conn.execute(
            """
            SELECT idempotency_key, status FROM generation_requests
            WHERE task_id = ? AND status IN ('authorized', 'awaiting_artifact')
            ORDER BY created_at ASC
            """,
            (task_id,),
        ).fetchall()
        awaiting_keys = [
            r["idempotency_key"] for r in open_requests if r["status"] == "awaiting_artifact"
        ]
        if awaiting_keys:
            raise StateError(
                "awaiting_unresolved_receipt",
                (
                    f"Stopping generation request: unresolved uncertain receipt(s) waiting for original "
                    f"artifact: {', '.join(awaiting_keys)}. Submit the original PNG via `sfart gen receipt` "
                    "or finalize as failed before requesting a new generation."
                ),
                {"awaiting_keys": awaiting_keys},
            )
        authorized_keys = [
            r["idempotency_key"] for r in open_requests if r["status"] == "authorized"
        ]
        if authorized_keys:
            raise StateError(
                "pending_generation_authorized",
                (
                    f"Stopping generation request: open authorized generation key(s) "
                    f"{', '.join(authorized_keys)} have no final receipt yet. "
                    "Record `sfart gen receipt --status delivered --artifact <png>` (received_verified) "
                    "or `--status failed` before authorizing a new key."
                ),
                {"authorized_keys": authorized_keys},
            )

        if used_count >= max_gen:
            raise StateError(
                "generation_limit_exceeded",
                (
                    f"Generation authorization cap reached ({used_count}/{max_gen}). "
                    "Stopping without authorizing additional generations."
                ),
                {"generations_used": used_count, "max_generations": max_gen},
            )

        now = utc_now()
        request_id = new_id("gen")
        conn.execute(
            """
            INSERT INTO generation_requests (
                request_id, task_id, idempotency_key, input_fingerprint,
                prompt, params_json, input_files_json, tool_hint,
                status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'authorized', ?, ?)
            """,
            (
                request_id,
                task_id,
                clean_key,
                fingerprint,
                clean_prompt,
                json.dumps(clean_params, sort_keys=True, ensure_ascii=False),
                json.dumps(input_hashes),
                clean_tool,
                now,
                now,
            ),
        )
        new_used = used_count + 1

    return {
        "ok": True,
        "idempotent_replay": False,
        "request_id": request_id,
        "task_id": task_id,
        "idempotency_key": clean_key,
        "input_fingerprint": fingerprint,
        "status": "authorized",
        "generations_used": new_used,
        "max_generations": max_gen,
        "budget_charged": True,
        "handoff_mode": "manual_offline_import",
    }


def record_generation_receipt(
    store: WorkspaceStore,
    *,
    task_id: str,
    idempotency_key: str,
    receipt_status: str,
    artifact_path: Path | None = None,
    external_ref: str = "",
    note: str = "",
) -> dict[str, Any]:
    """Record a replayable receipt for an authorized generation request.

    If receipt status is 'uncertain' or 'delivered' without an artifact file,
    the request transitions to 'awaiting_artifact' ("等待原件") rather than
    fabricating completion or silently consuming another generation slot.
    """
    clean_key = validate_identifier(idempotency_key, "idempotency_key")
    clean_status = receipt_status.strip().lower()
    if clean_status not in ("delivered", "uncertain", "failed"):
        raise ValidationError(
            "invalid_receipt_status",
            f"--status must be one of ['delivered', 'uncertain', 'failed'], got '{receipt_status}'.",
        )
    clean_ref = external_ref.strip()
    clean_note = note.strip()

    with store.transaction() as conn:
        task_row = conn.execute(
            "SELECT * FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if task_row is None:
            raise ValidationError("task_not_found", f"Task '{task_id}' does not exist.")

        gen_row = conn.execute(
            "SELECT * FROM generation_requests WHERE task_id = ? AND idempotency_key = ?",
            (task_id, clean_key),
        ).fetchone()
        if gen_row is None:
            raise ValidationError(
                "gen_key_not_found",
                f"Generation key '{clean_key}' not found on task '{task_id}'.",
            )

        now = utc_now()

        # Uncertain receipt OR delivered without original PNG -> wait for original artifact.
        if clean_status == "uncertain" or (clean_status == "delivered" and artifact_path is None):
            if gen_row["status"] == "received_verified":
                raise IntegrityError(
                    "receipt_conflict",
                    f"Generation key '{clean_key}' already has a verified artifact; cannot mark uncertain.",
                )
            if gen_row["status"] == "failed":
                raise IntegrityError(
                    "receipt_conflict",
                    f"Generation key '{clean_key}' was already finalized as failed.",
                )
            receipt_reason = (
                "uncertain_receipt" if clean_status == "uncertain" else "delivered_without_artifact"
            )
            receipt_sha = sha256_json(
                {
                    "status": "awaiting_artifact",
                    "receipt_status": receipt_reason,
                    "external_ref": clean_ref,
                    "note": clean_note,
                }
            )
            is_replay = (
                gen_row["status"] == "awaiting_artifact"
                and gen_row["receipt_sha256"] == receipt_sha
            )
            if gen_row["status"] == "awaiting_artifact" and not is_replay:
                if gen_row["external_ref"] != clean_ref:
                    raise IntegrityError(
                        "receipt_conflict",
                        (
                            f"Generation key '{clean_key}' already recorded an awaiting receipt "
                            "with a different --external-ref."
                        ),
                        {
                            "existing_external_ref": gen_row["external_ref"],
                            "submitted_external_ref": clean_ref,
                        },
                    )
            if not is_replay:
                conn.execute(
                    """
                    UPDATE generation_requests
                    SET status = 'awaiting_artifact',
                        receipt_status = ?,
                        external_ref = ?,
                        receipt_note = ?,
                        receipt_sha256 = ?,
                        updated_at = ?
                    WHERE request_id = ?
                    """,
                    (
                        receipt_reason,
                        clean_ref,
                        clean_note,
                        receipt_sha,
                        now,
                        gen_row["request_id"],
                    ),
                )
            return {
                "ok": True,
                "idempotent_replay": is_replay,
                "request_id": gen_row["request_id"],
                "task_id": task_id,
                "idempotency_key": clean_key,
                "status": "awaiting_artifact",
                "receipt_status": receipt_reason,
                "external_ref": clean_ref,
                "waiting_for_original": True,
                "next_step": (
                    f"Wait for or locate the original PNG output and supply it via: "
                    f"sfart gen receipt --workspace {shlex.quote(store.workspace_arg)} "
                    f"--task {shlex.quote(task_id)} --key {shlex.quote(clean_key)} "
                    f"--status delivered --artifact <file.png>"
                ),
            }

        if clean_status == "failed":
            if artifact_path is not None:
                raise ValidationError(
                    "failed_receipt_with_artifact",
                    "Do not pass --artifact when recording --status failed.",
                )
            if gen_row["status"] == "received_verified":
                raise IntegrityError(
                    "receipt_conflict",
                    f"Generation key '{clean_key}' already has a verified artifact; cannot mark failed.",
                )
            receipt_sha = sha256_json(
                {"status": "failed", "external_ref": clean_ref, "note": clean_note}
            )
            if gen_row["status"] == "failed":
                if gen_row["receipt_sha256"] == receipt_sha:
                    return {
                        "ok": True,
                        "idempotent_replay": True,
                        "request_id": gen_row["request_id"],
                        "task_id": task_id,
                        "idempotency_key": clean_key,
                        "status": "failed",
                        "waiting_for_original": False,
                    }
                raise IntegrityError(
                    "receipt_conflict",
                    f"Generation key '{clean_key}' already recorded a different failed receipt.",
                )
            conn.execute(
                """
                UPDATE generation_requests
                SET status = 'failed',
                    receipt_status = 'failed',
                    external_ref = ?,
                    receipt_note = ?,
                    receipt_sha256 = ?,
                    updated_at = ?
                WHERE request_id = ?
                """,
                (clean_ref, clean_note, receipt_sha, now, gen_row["request_id"]),
            )
            return {
                "ok": True,
                "idempotent_replay": False,
                "request_id": gen_row["request_id"],
                "task_id": task_id,
                "idempotency_key": clean_key,
                "status": "failed",
                "waiting_for_original": False,
            }

        # clean_status == "delivered" and artifact_path is not None
        assert artifact_path is not None
        if gen_row["status"] == "failed":
            raise IntegrityError(
                "receipt_conflict",
                f"Generation key '{clean_key}' was already finalized as failed.",
            )

        artifact_bytes, digest = read_and_inspect_png(artifact_path)
        if task_row["baseline_width"] is not None:
            if (
                digest.width != int(task_row["baseline_width"])
                or digest.height != int(task_row["baseline_height"])
            ):
                raise ValidationError(
                    "dimension_mismatch",
                    (
                        f"Delivered artifact dimensions {digest.width}x{digest.height} do not match "
                        f"baseline dimensions {task_row['baseline_width']}x{task_row['baseline_height']}."
                    ),
                )

        receipt_sha = sha256_json(
            {
                "status": "received_verified",
                "artifact_file_sha256": digest.file_sha256,
                "artifact_rgba_sha256": digest.rgba_sha256,
                "external_ref": clean_ref,
                "note": clean_note,
            }
        )

        if gen_row["status"] == "received_verified":
            if (
                gen_row["artifact_file_sha256"] == digest.file_sha256
                and gen_row["artifact_rgba_sha256"] == digest.rgba_sha256
                and gen_row["external_ref"] == clean_ref
                and gen_row["receipt_note"] == clean_note
            ):
                return {
                    "ok": True,
                    "idempotent_replay": True,
                    "request_id": gen_row["request_id"],
                    "task_id": task_id,
                    "idempotency_key": clean_key,
                    "status": "received_verified",
                    "external_ref": clean_ref,
                    "artifact_file_sha256": digest.file_sha256,
                    "artifact_rgba_sha256": digest.rgba_sha256,
                    "waiting_for_original": False,
                }
            if gen_row["external_ref"] != clean_ref:
                raise IntegrityError(
                    "receipt_conflict",
                    (
                        f"Generation key '{clean_key}' already verified a receipt with a different "
                        "--external-ref. Refusing conflicting receipt even when artifact bytes match."
                    ),
                    {
                        "existing_external_ref": gen_row["external_ref"],
                        "submitted_external_ref": clean_ref,
                    },
                )
            if (
                gen_row["artifact_file_sha256"] != digest.file_sha256
                or gen_row["artifact_rgba_sha256"] != digest.rgba_sha256
            ):
                raise IntegrityError(
                    "receipt_conflict",
                    (
                        f"Generation key '{clean_key}' already verified a different artifact "
                        f"({gen_row['artifact_file_sha256']}). Refusing conflicting receipt."
                    ),
                )
            raise IntegrityError(
                "receipt_conflict",
                (
                    f"Generation key '{clean_key}' already verified a receipt with a different --note. "
                    "Refusing conflicting receipt."
                ),
            )

        if (
            gen_row["status"] == "awaiting_artifact"
            and gen_row["external_ref"]
            and clean_ref
            and gen_row["external_ref"] != clean_ref
        ):
            raise IntegrityError(
                "receipt_conflict",
                (
                    f"Generation key '{clean_key}' already recorded --external-ref "
                    f"'{gen_row['external_ref']}'; refusing conflicting --external-ref '{clean_ref}'."
                ),
                {
                    "existing_external_ref": gen_row["external_ref"],
                    "submitted_external_ref": clean_ref,
                },
            )

        blob_rel, blob_sha = store.store_verified_bytes(
            artifact_bytes, "png", expected_sha256=digest.file_sha256
        )
        if blob_sha != digest.file_sha256:
            raise IntegrityError(
                "source_file_changed",
                "Generation receipt artifact digest mismatch between inspection and blob storage.",
            )

        conn.execute(
            """
            UPDATE generation_requests
            SET status = 'received_verified',
                receipt_status = 'delivered',
                external_ref = ?,
                artifact_relpath = ?,
                artifact_file_sha256 = ?,
                artifact_rgba_sha256 = ?,
                receipt_note = ?,
                receipt_sha256 = ?,
                updated_at = ?
            WHERE request_id = ?
            """,
            (
                clean_ref,
                blob_rel,
                blob_sha,
                digest.rgba_sha256,
                clean_note,
                receipt_sha,
                now,
                gen_row["request_id"],
            ),
        )

    return {
        "ok": True,
        "idempotent_replay": False,
        "request_id": gen_row["request_id"],
        "task_id": task_id,
        "idempotency_key": clean_key,
        "status": "received_verified",
        "external_ref": clean_ref,
        "artifact_file_sha256": blob_sha,
        "artifact_rgba_sha256": digest.rgba_sha256,
        "dimensions": [digest.width, digest.height],
        "waiting_for_original": False,
        "next_step": (
            f"sfart candidate register --workspace {shlex.quote(store.workspace_arg)} "
            f"--task {shlex.quote(task_id)} --from-gen-key {shlex.quote(clean_key)}"
        ),
    }


def list_generation_requests(store: WorkspaceStore, *, task_id: str) -> dict[str, Any]:
    """List generation requests and budget usage for a task."""
    with store.readonly() as conn:
        task_row = conn.execute(
            "SELECT task_id, max_generations FROM tasks WHERE task_id = ?", (task_id,)
        ).fetchone()
        if task_row is None:
            raise ValidationError("task_not_found", f"Task '{task_id}' does not exist.")

        rows = conn.execute(
            """
            SELECT request_id, idempotency_key, input_fingerprint, tool_hint,
                   status, receipt_status, external_ref,
                   artifact_file_sha256, artifact_rgba_sha256,
                   created_at, updated_at
            FROM generation_requests
            WHERE task_id = ?
            ORDER BY created_at ASC
            """,
            (task_id,),
        ).fetchall()

    return {
        "ok": True,
        "task_id": task_id,
        "generations_used": len(rows),
        "max_generations": int(task_row["max_generations"]),
        "requests": [dict(r) for r in rows],
    }
