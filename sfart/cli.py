"""Command-line interface for SoloForge Art Automation (`sfart` / `python -m sfart`)."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Sequence

from sfart import PACKAGE_NAME, __version__
from sfart.db import WorkspaceStore
from sfart.demo import run_demo
from sfart.errors import SfartError, ValidationError
from sfart.glb import inspect_glb
from sfart.handoff import list_generation_requests, record_generation_receipt, request_generation
from sfart.imaging import EditRect
from sfart.model3d import (
    add_model_render,
    adjudicate_render,
    export_render_review_packets,
    get_model_status,
    register_model,
    signoff_model,
    submit_render_review,
)
from sfart.review import load_review_report_file
from sfart.workflow import (
    adjudicate_task,
    create_task,
    deliver_task,
    export_task_review_packets,
    get_task_status,
    register_candidate,
    resolve_human_hold,
    restore_task_candidate,
    signoff_task,
    submit_2d_review,
)


def _add_workspace_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--workspace",
        default=".sfart",
        help="Workspace directory for SQLite state and verified copies (default: .sfart).",
    )


def _add_json_arg(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--json",
        action="store_true",
        default=argparse.SUPPRESS,
        dest="as_json",
        help="Emit machine-readable JSON output.",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="sfart",
        description=(
            f"{PACKAGE_NAME} v{__version__} — Offline CLI for 2D/3D art review, "
            "RGBA protected-region recovery, dual blind review material separation, "
            "replayable generation handoff, and limited read-only GLB precheck."
        ),
    )
    parser.add_argument("--version", action="version", version=f"{PACKAGE_NAME} {__version__}")
    _add_json_arg(parser)

    sub = parser.add_subparsers(dest="command", required=True)

    # --- demo ---
    p_demo = sub.add_parser("demo", help="Run the offline fictional lantern demo in a new or empty directory.")
    p_demo.add_argument(
        "--work",
        required=True,
        help="New or empty directory for demo outputs (refuses non-empty directories).",
    )
    _add_json_arg(p_demo)

    # --- task ---
    p_task = sub.add_parser("task", help="Manage 2D art tasks.")
    _add_json_arg(p_task)
    task_sub = p_task.add_subparsers(dest="task_cmd", required=True)

    p_tcreate = task_sub.add_parser("create", help="Create a new 2D review task.")
    _add_workspace_arg(p_tcreate)
    p_tcreate.add_argument("--goal", required=True, help="Task goal description.")
    p_tcreate.add_argument("--max-reworks", required=True, type=int, help="Explicit rework cap (>= 0).")
    p_tcreate.add_argument("--max-generations", type=int, default=None, help="Explicit generation authorization cap.")
    p_tcreate.add_argument("--baseline", default=None, help="Optional baseline PNG path.")
    p_tcreate.add_argument("--edit-rect", default=None, help="Editable rectangle 'x,y,w,h' (requires --baseline).")
    p_tcreate.add_argument("--reference", action="append", default=[], help="Reference PNG for Seat B (repeatable).")
    p_tcreate.add_argument("--requirement", action="append", default=[], help="Confirmed neutral requirement for Seat B (repeatable).")
    p_tcreate.add_argument("--neutral-question", action="append", default=[], help="Neutral inspection question (repeatable).")
    p_tcreate.add_argument("--task-id", default=None, help="Optional explicit task ID.")
    _add_json_arg(p_tcreate)

    # --- status / next ---
    p_status = sub.add_parser("status", help="Show workspace tasks or detailed status for one task.")
    _add_workspace_arg(p_status)
    p_status.add_argument("--task", default=None, help="Task ID (omit to list all tasks).")
    _add_json_arg(p_status)

    p_next = sub.add_parser("next", help="Show the concrete next step for a task.")
    _add_workspace_arg(p_next)
    p_next.add_argument("--task", required=True, help="Task ID.")
    _add_json_arg(p_next)

    # --- candidate ---
    p_cand = sub.add_parser("candidate", help="Register candidate PNG revisions.")
    _add_json_arg(p_cand)
    cand_sub = p_cand.add_subparsers(dest="cand_cmd", required=True)
    p_creg = cand_sub.add_parser("register", help="Register a single active candidate PNG for the task.")
    _add_workspace_arg(p_creg)
    p_creg.add_argument("--task", required=True, help="Task ID.")
    p_creg.add_argument("--image", default=None, help="Candidate PNG file path.")
    p_creg.add_argument("--from-gen-key", default=None, help="Use verified artifact from a generation handoff key.")
    p_creg.add_argument("--note", default="", help="Optional note for this round.")
    _add_json_arg(p_creg)

    # --- restore ---
    p_restore = sub.add_parser(
        "restore",
        help="Restore pixels outside edit-rect from verified baseline to a brand-new .png file.",
    )
    _add_workspace_arg(p_restore)
    p_restore.add_argument("--task", required=True, help="Task ID.")
    p_restore.add_argument(
        "--output",
        required=True,
        help="New .png output path outside the workspace (never overwrites existing files or symlinks).",
    )
    _add_json_arg(p_restore)

    # --- review ---
    p_rev = sub.add_parser("review", help="Dual blind review packet export, submission, and adjudication.")
    _add_json_arg(p_rev)
    rev_sub = p_rev.add_subparsers(dest="rev_cmd", required=True)

    p_rexport = rev_sub.add_parser("export", help="Export Seat A and Seat B anonymous packets.")
    _add_workspace_arg(p_rexport)
    p_rexport.add_argument("--task", required=True, help="Task ID.")
    p_rexport.add_argument("--out", required=True, help="Empty directory for Seat A / Seat B packets.")
    p_rexport.add_argument(
        "--reissue",
        action="store_true",
        help="Expire only unsubmitted active seat packet(s) and reissue them (submitted votes remain permanent).",
    )
    _add_json_arg(p_rexport)

    p_rsubmit = rev_sub.add_parser("submit", help="Submit one independent Seat A or Seat B review report.")
    _add_workspace_arg(p_rsubmit)
    p_rsubmit.add_argument("--report", default=None, help="Path to filled review JSON report.")
    p_rsubmit.add_argument("--task", default=None, help="Optional task ID verification guard.")
    p_rsubmit.add_argument("--seat", default=None, help="Seat ('A' or 'B') when submitting without --report.")
    p_rsubmit.add_argument("--receipt", default=None, help="Receipt code when submitting without --report.")
    p_rsubmit.add_argument("--packet-sha256", default=None, help="Packet SHA-256 when submitting without --report.")
    p_rsubmit.add_argument("--subject-rgba-sha256", default=None, help="Optional subject RGBA SHA-256.")
    p_rsubmit.add_argument("--verdict", default=None, help="Verdict: approve, reject, or uncertain.")
    p_rsubmit.add_argument("--evidence", action="append", default=None, help="Concrete observation (repeatable).")
    p_rsubmit.add_argument("--summary", default="", help="Brief summary.")
    p_rsubmit.add_argument("--issue", action="append", default=None, help="Issue note (repeatable).")
    p_rsubmit.add_argument("--reviewer", default="", help="Optional reviewer label.")
    _add_json_arg(p_rsubmit)

    p_radj = rev_sub.add_parser("adjudicate", help="Adjudicate Seat A + Seat B reports and protected-region check.")
    _add_workspace_arg(p_radj)
    p_radj.add_argument("--task", required=True, help="Task ID.")
    _add_json_arg(p_radj)

    p_rhold = rev_sub.add_parser("resolve-hold", help="Explicitly return a needs_human_check candidate to rework.")
    _add_workspace_arg(p_rhold)
    p_rhold.add_argument("--task", required=True, help="Task ID.")
    p_rhold.add_argument("--decision", required=True, choices=["reject"], help="Resolution decision.")
    p_rhold.add_argument("--reason", required=True, help="Human audit reason.")
    _add_json_arg(p_rhold)

    # --- signoff / deliver ---
    p_sign = sub.add_parser("signoff", help="Explicit author sign-off after dual blind review passes.")
    _add_workspace_arg(p_sign)
    p_sign.add_argument("--task", required=True, help="Task ID.")
    p_sign.add_argument("--signer", required=True, help="Author/signer label.")
    p_sign.add_argument("--confirm", action="store_true", help="Explicitly confirm sign-off.")
    p_sign.add_argument("--candidate-sha256", default=None, help="Optional expected candidate SHA-256.")
    p_sign.add_argument("--note", default="", help="Optional sign-off note.")
    _add_json_arg(p_sign)

    p_deliv = sub.add_parser("deliver", help="Re-verify originals and export clean delivery bundle.")
    _add_workspace_arg(p_deliv)
    p_deliv.add_argument("--task", required=True, help="Task ID.")
    p_deliv.add_argument("--out", required=True, help="Empty directory for clean final asset + sanitized manifest.")
    _add_json_arg(p_deliv)

    # --- gen (offline replayable generation handoff) ---
    p_gen = sub.add_parser("gen", help="Offline replayable generation handoff (no paid APIs).")
    _add_json_arg(p_gen)
    gen_sub = p_gen.add_subparsers(dest="gen_cmd", required=True)

    p_greq = gen_sub.add_parser("request", help="Authorize or idempotently replay a generation handoff ticket.")
    _add_workspace_arg(p_greq)
    p_greq.add_argument("--task", required=True, help="Task ID.")
    p_greq.add_argument("--key", required=True, help="Stable idempotency key.")
    p_greq.add_argument("--prompt", required=True, help="Generation prompt/instructions.")
    p_greq.add_argument("--input-file", action="append", default=[], help="Input file hashed into fingerprint (repeatable).")
    p_greq.add_argument("--params-json", default="{}", help="JSON object of generation parameters.")
    p_greq.add_argument("--tool-hint", default="", help="Optional external tool/artist label.")
    _add_json_arg(p_greq)

    p_grec = gen_sub.add_parser("receipt", help="Record delivery, uncertain receipt, or failure for a generation key.")
    _add_workspace_arg(p_grec)
    p_grec.add_argument("--task", required=True, help="Task ID.")
    p_grec.add_argument("--key", required=True, help="Stable idempotency key.")
    p_grec.add_argument("--status", required=True, choices=["delivered", "uncertain", "failed"], help="Receipt status.")
    p_grec.add_argument("--artifact", default=None, help="Original PNG artifact path (required to verify delivery).")
    p_grec.add_argument("--external-ref", default="", help="Optional external tool reference ID.")
    p_grec.add_argument("--note", default="", help="Optional receipt note.")
    _add_json_arg(p_grec)

    p_glist = gen_sub.add_parser("list", help="List generation handoff requests and budget usage.")
    _add_workspace_arg(p_glist)
    p_glist.add_argument("--task", required=True, help="Task ID.")
    _add_json_arg(p_glist)

    # --- model (3D GLB precheck + post-2D render dual blind review) ---
    p_mod = sub.add_parser("model", help="Limited read-only GLB precheck and post-2D-approval 3D render review.")
    _add_json_arg(p_mod)
    mod_sub = p_mod.add_subparsers(dest="model_cmd", required=True)

    p_minspect = mod_sub.add_parser(
        "inspect",
        help="Limited read-only structural precheck of a self-contained uncompressed GLB.",
    )
    p_minspect.add_argument("glb", help="Path to .glb file.")
    _add_json_arg(p_minspect)

    p_mreg = mod_sub.add_parser("register", help="Register a valid self-contained GLB after 2D concept approval.")
    _add_workspace_arg(p_mreg)
    p_mreg.add_argument("--task", required=True, help="Signed-off 2D Task ID.")
    p_mreg.add_argument("--glb", required=True, help="Path to self-contained .glb file.")
    p_mreg.add_argument("--model-id", default=None, help="Optional explicit model ID.")
    _add_json_arg(p_mreg)

    p_mstat = mod_sub.add_parser("status", help="Inspect registered 3D model summary, render reviews, and unverified items.")
    _add_workspace_arg(p_mstat)
    p_mstat.add_argument("--task", required=True, help="Task ID.")
    p_mstat.add_argument("--model-id", default=None, help="Optional model ID.")
    _add_json_arg(p_mstat)

    p_mradd = mod_sub.add_parser("render-add", help="Register one rendered PNG view for dual blind review.")
    _add_workspace_arg(p_mradd)
    p_mradd.add_argument("--task", required=True, help="Task ID.")
    p_mradd.add_argument("--model-id", required=True, help="Model ID.")
    p_mradd.add_argument("--view", required=True, help="View name (e.g., front, back, closeup_hands).")
    p_mradd.add_argument("--image", required=True, help="Actual rendered PNG path.")
    _add_json_arg(p_mradd)

    p_mrexp = mod_sub.add_parser("render-export", help="Export Seat A / Seat B blind packets for one 3D render view.")
    _add_workspace_arg(p_mrexp)
    p_mrexp.add_argument("--task", required=True, help="Task ID.")
    p_mrexp.add_argument("--model-id", required=True, help="Model ID.")
    p_mrexp.add_argument("--view", required=True, help="View name.")
    p_mrexp.add_argument("--out", required=True, help="Empty directory for blind packets.")
    p_mrexp.add_argument(
        "--reissue",
        action="store_true",
        help="Expire only unsubmitted active seat packet(s) and reissue them (submitted votes remain permanent).",
    )
    _add_json_arg(p_mrexp)

    p_mrsub = mod_sub.add_parser("render-submit", help="Submit one Seat A or Seat B review report for a 3D render view.")
    _add_workspace_arg(p_mrsub)
    p_mrsub.add_argument("--report", default=None, help="Path to filled 3D render review JSON report.")
    p_mrsub.add_argument("--task", default=None, help="Optional task ID guard.")
    p_mrsub.add_argument("--seat", default=None, help="Seat ('A' or 'B').")
    p_mrsub.add_argument("--receipt", default=None, help="Receipt code.")
    p_mrsub.add_argument("--packet-sha256", default=None, help="Packet SHA-256.")
    p_mrsub.add_argument("--subject-rgba-sha256", default=None, help="Optional subject RGBA SHA-256.")
    p_mrsub.add_argument("--verdict", default=None, help="Verdict: approve, reject, or uncertain.")
    p_mrsub.add_argument("--evidence", action="append", default=None, help="Concrete visual observation (repeatable).")
    p_mrsub.add_argument("--summary", default="", help="Brief summary.")
    p_mrsub.add_argument("--issue", action="append", default=None, help="Issue note (repeatable).")
    p_mrsub.add_argument("--reviewer", default="", help="Optional reviewer label.")
    _add_json_arg(p_mrsub)

    p_mradj = mod_sub.add_parser("render-adjudicate", help="Adjudicate Seat A + Seat B reports for one 3D render view.")
    _add_workspace_arg(p_mradj)
    p_mradj.add_argument("--task", required=True, help="Task ID.")
    p_mradj.add_argument("--model-id", required=True, help="Model ID.")
    p_mradj.add_argument("--view", required=True, help="View name.")
    _add_json_arg(p_mradj)

    p_msign = mod_sub.add_parser("signoff", help="Sign off a 3D model after all render views pass dual blind review.")
    _add_workspace_arg(p_msign)
    p_msign.add_argument("--task", required=True, help="Task ID.")
    p_msign.add_argument("--model-id", required=True, help="Model ID.")
    p_msign.add_argument("--signer", required=True, help="Author/signer label.")
    p_msign.add_argument("--confirm", action="store_true", help="Confirm model sign-off.")
    p_msign.add_argument("--ack-unverified", action="store_true", help="Explicitly acknowledge unverified 3D items.")
    p_msign.add_argument("--note", default="", help="Optional sign-off note.")
    _add_json_arg(p_msign)

    return parser


def _extract_review_args(args: argparse.Namespace) -> dict[str, Any]:
    if args.report is not None:
        if not args.report.strip():
            raise ValidationError("report_file_missing", "Review report path for --report must be non-empty.")
        data = load_review_report_file(Path(args.report))
        if "issues" in data and not isinstance(data["issues"], list):
            raise ValidationError("invalid_issues_format", "Field 'issues' must be a list of strings.")
        return {
            "from_report": True,
            "report_scope": data.get("scope"),
            "seat": data.get("seat", ""),
            "receipt_code": data.get("receipt_code", ""),
            "packet_sha256": data.get("packet_sha256", ""),
            "subject_rgba_sha256": data.get("subject_rgba_sha256"),
            "verdict": data.get("verdict", ""),
            "evidence": data.get("evidence", []),
            "summary": data.get("summary", ""),
            "issues": data.get("issues", []),
            "reviewer_label": data.get("reviewer_label", ""),
        }
    if not (args.seat and args.receipt and args.packet_sha256 and args.verdict):
        raise ValidationError(
            "missing_review_fields",
            "Provide --report <file.json> OR all of --seat, --receipt, --packet-sha256, and --verdict.",
        )
    return {
        "from_report": False,
        "report_scope": None,
        "seat": args.seat,
        "receipt_code": args.receipt,
        "packet_sha256": args.packet_sha256,
        "subject_rgba_sha256": args.subject_rgba_sha256,
        "verdict": args.verdict,
        "evidence": args.evidence if args.evidence is not None else [],
        "summary": args.summary,
        "issues": args.issue if args.issue is not None else [],
        "reviewer_label": args.reviewer,
    }


def _print_result(payload: dict[str, Any], *, as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    # Concise structured human-readable output.
    for key, value in payload.items():
        if isinstance(value, (dict, list)):
            print(f"{key}: {json.dumps(value, ensure_ascii=False)}")
        else:
            print(f"{key}: {value}")


def _require_non_empty_path(raw: str, flag_name: str, error_code: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ValidationError(error_code, f"Path for {flag_name} must be non-empty.")
    return Path(raw)


def _dispatch(args: argparse.Namespace) -> tuple[dict[str, Any], int]:
    cmd = args.command

    if cmd == "demo":
        res = run_demo(_require_non_empty_path(args.work, "--work", "invalid_demo_work"))
        return res, 0

    if cmd == "model" and args.model_cmd == "inspect":
        result = inspect_glb(Path(args.glb))
        return result.to_dict(), (0 if result.valid else 1)

    store = WorkspaceStore(Path(args.workspace), workspace_arg=args.workspace)

    if cmd == "task" and args.task_cmd == "create":
        edit_rect = EditRect.parse(args.edit_rect) if args.edit_rect is not None else None
        if args.baseline is not None and not args.baseline.strip():
            raise ValidationError("image_not_found", "PNG path for --baseline must be non-empty.")
        res = create_task(
            store,
            goal=args.goal,
            max_reworks=args.max_reworks,
            baseline_path=Path(args.baseline) if args.baseline is not None else None,
            edit_rect=edit_rect,
            reference_paths=[Path(p) for p in args.reference],
            requirements=list(args.requirement),
            neutral_questions=list(args.neutral_question),
            max_generations=args.max_generations,
            task_id=args.task_id,
        )
        return res, 0

    if cmd == "status":
        return get_task_status(store, task_id=args.task), 0

    if cmd == "next":
        st = get_task_status(store, task_id=args.task)
        return {
            "ok": True,
            "task_id": st["task_id"],
            "status": st["status"],
            "next_step": st["next_step"],
        }, 0

    if cmd == "candidate" and args.cand_cmd == "register":
        if args.image is not None and not args.image.strip():
            raise ValidationError("image_not_found", "PNG path for --image must be non-empty.")
        res = register_candidate(
            store,
            task_id=args.task,
            image_path=Path(args.image) if args.image is not None else None,
            from_gen_key=args.from_gen_key,
            note=args.note,
        )
        return res, 0

    if cmd == "restore":
        res = restore_task_candidate(
            store,
            task_id=args.task,
            output_path=_require_non_empty_path(args.output, "--output", "invalid_output_path"),
        )
        return res, 0

    if cmd == "review":
        if args.rev_cmd == "export":
            res = export_task_review_packets(
                store,
                task_id=args.task,
                out_dir=_require_non_empty_path(args.out, "--out", "invalid_output_dir"),
                reissue=args.reissue,
            )
            return res, 0
        if args.rev_cmd == "submit":
            fields = _extract_review_args(args)
            res = submit_2d_review(store, task_id=args.task, **fields)
            return res, 0
        if args.rev_cmd == "adjudicate":
            return adjudicate_task(store, task_id=args.task), 0
        if args.rev_cmd == "resolve-hold":
            res = resolve_human_hold(
                store,
                task_id=args.task,
                decision=args.decision,
                reason=args.reason,
            )
            return res, 0

    if cmd == "signoff":
        res = signoff_task(
            store,
            task_id=args.task,
            signer=args.signer,
            confirmed=args.confirm,
            candidate_sha256=args.candidate_sha256,
            note=args.note,
        )
        return res, 0

    if cmd == "deliver":
        return deliver_task(
            store,
            task_id=args.task,
            out_dir=_require_non_empty_path(args.out, "--out", "invalid_output_dir"),
        ), 0

    if cmd == "gen":
        if args.gen_cmd == "request":
            try:
                params = json.loads(args.params_json)
            except (json.JSONDecodeError, RecursionError, ValueError) as exc:
                raise ValidationError("invalid_params_json", f"Invalid --params-json: {exc}") from exc
            if not isinstance(params, dict):
                raise ValidationError("invalid_params", "--params-json must decode to a JSON object.")
            res = request_generation(
                store,
                task_id=args.task,
                idempotency_key=args.key,
                prompt=args.prompt,
                input_files=[Path(p) for p in args.input_file],
                params=params,
                tool_hint=args.tool_hint,
            )
            return res, 0
        if args.gen_cmd == "receipt":
            if args.artifact is not None and not args.artifact.strip():
                raise ValidationError("image_not_found", "PNG path for --artifact must be non-empty.")
            res = record_generation_receipt(
                store,
                task_id=args.task,
                idempotency_key=args.key,
                receipt_status=args.status,
                artifact_path=Path(args.artifact) if args.artifact is not None else None,
                external_ref=args.external_ref,
                note=args.note,
            )
            return res, 0
        if args.gen_cmd == "list":
            return list_generation_requests(store, task_id=args.task), 0

    if cmd == "model":
        if args.model_cmd == "register":
            res = register_model(
                store,
                task_id=args.task,
                glb_path=Path(args.glb),
                model_id=args.model_id,
            )
            return res, 0
        if args.model_cmd == "status":
            return get_model_status(store, task_id=args.task, model_id=args.model_id), 0
        if args.model_cmd == "render-add":
            res = add_model_render(
                store,
                task_id=args.task,
                model_id=args.model_id,
                view_name=args.view,
                image_path=Path(args.image),
            )
            return res, 0
        if args.model_cmd == "render-export":
            res = export_render_review_packets(
                store,
                task_id=args.task,
                model_id=args.model_id,
                view_name=args.view,
                out_dir=_require_non_empty_path(args.out, "--out", "invalid_output_dir"),
                reissue=args.reissue,
            )
            return res, 0
        if args.model_cmd == "render-submit":
            fields = _extract_review_args(args)
            res = submit_render_review(store, task_id=args.task, **fields)
            return res, 0
        if args.model_cmd == "render-adjudicate":
            res = adjudicate_render(
                store,
                task_id=args.task,
                model_id=args.model_id,
                view_name=args.view,
            )
            return res, 0
        if args.model_cmd == "signoff":
            res = signoff_model(
                store,
                task_id=args.task,
                model_id=args.model_id,
                signer=args.signer,
                confirmed=args.confirm,
                ack_unverified=args.ack_unverified,
                note=args.note,
            )
            return res, 0

    raise ValidationError("unknown_command", "Unsupported command.")


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point returning a POSIX exit code."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    as_json = bool(getattr(args, "as_json", False))
    try:
        payload, exit_code = _dispatch(args)
    except SfartError as err:
        if as_json:
            print(json.dumps(err.to_dict(), indent=2, ensure_ascii=False))
        else:
            print(f"[{err.code}] {err.message}", file=sys.stderr)
        return err.exit_code
    _print_result(payload, as_json=as_json)
    return exit_code
