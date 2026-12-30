"""Tests for dual blind review material separation, metadata stripping, receipt security, resumption, disagreement, and evidence checks."""

from __future__ import annotations

import json
import os
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from sfart.errors import ValidationError
from sfart.review import evaluate_evidence, load_review_report_file
from tests.helpers import clean_subprocess_env, make_rgba_png, read_png_chunk_types, run_cli


class BlindReviewTests(unittest.TestCase):
    def test_metadata_stripping_and_material_separation_and_sanitized_manifest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            secret_meta = {
                "Author": "InternalArtist42",
                "Prompt": "secret generation prompt xyz",
                "Workflow": "private-graph-json",
                "Comment": "do not leak me",
            }
            ref_png = make_rgba_png(
                root / "secret_reference_name.png",
                size=(32, 32),
                fill=(40, 40, 50, 255),
                metadata=secret_meta,
            )
            cand_png = make_rgba_png(
                root / "secret_candidate_name.png",
                size=(32, 32),
                fill=(40, 40, 50, 255),
                patches=[((4, 4, 16, 16), (220, 170, 50, 255))],
                metadata=secret_meta,
            )
            # Confirm input PNG actually has tEXt metadata chunks!
            self.assertIn(b"tEXt", read_png_chunk_types(cand_png))
            self.assertIn(b"tEXt", read_png_chunk_types(ref_png))

            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "blind-sep",
                "--goal", "UNIQUE_GOAL_PHRASE_DO_NOT_LEAK_TO_SEAT_A",
                "--reference", str(ref_png),
                "--requirement", "UNIQUE_REQUIREMENT_ONLY_FOR_SEAT_B",
                "--max-reworks", "2", "--json",
            )
            run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "blind-sep", "--image", str(cand_png), "--json",
            )

            pkts = root / "pkts"
            proc, exp = run_cli(
                "review", "export", "--workspace", str(ws),
                "--task", "blind-sep", "--out", str(pkts), "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            assert exp is not None
            self.assertEqual(exp["isolation_claim"], "material_separation_only")

            # Verify PNG metadata completely stripped from Seat A subject, Seat B subject, and Seat B reference.
            for exported_img in (
                pkts / "seat_a" / "subject.png",
                pkts / "seat_b" / "subject.png",
                pkts / "seat_b" / "reference_01.png",
            ):
                self.assertTrue(exported_img.is_file())
                chunks = set(read_png_chunk_types(exported_img))
                self.assertLessEqual(chunks, {b"IHDR", b"IDAT", b"IEND"})
                raw_bytes = exported_img.read_bytes()
                self.assertNotIn(b"InternalArtist42", raw_bytes)
                self.assertNotIn(b"secret generation prompt", raw_bytes)

            # Verify Seat A material separation: NO reference image, NO goal, NO Seat B requirement, NO Seat B receipt, NO filenames!
            seat_a_files = sorted(p.name for p in (pkts / "seat_a").iterdir())
            self.assertNotIn("reference_01.png", seat_a_files)
            seat_a_text = (pkts / "seat_a" / "packet.json").read_text(encoding="utf-8")
            seat_b_packet = json.loads((pkts / "seat_b" / "packet.json").read_text(encoding="utf-8"))
            seat_a_packet = json.loads(seat_a_text)

            self.assertEqual(seat_a_packet["isolation_claim"], "material_separation_only")
            self.assertEqual(seat_b_packet["isolation_claim"], "material_separation_only")
            self.assertNotEqual(seat_a_packet["receipt_code"], seat_b_packet["receipt_code"])
            self.assertNotIn("UNIQUE_GOAL_PHRASE_DO_NOT_LEAK_TO_SEAT_A", seat_a_text)
            self.assertNotIn("UNIQUE_REQUIREMENT_ONLY_FOR_SEAT_B", seat_a_text)
            self.assertNotIn("secret_candidate_name", seat_a_text)
            self.assertNotIn("secret_reference_name", seat_a_text)
            self.assertNotIn(seat_b_packet["receipt_code"], seat_a_text)
            self.assertNotIn(str(root), seat_a_text)

            # Verify Seat B has reference and neutral requirement, and does NOT have Seat A receipt or local paths.
            self.assertEqual(len(seat_b_packet["reference_images"]), 1)
            self.assertIn("UNIQUE_REQUIREMENT_ONLY_FOR_SEAT_B", seat_b_packet["neutral_requirements"])
            seat_b_text = json.dumps(seat_b_packet)
            self.assertNotIn(seat_a_packet["receipt_code"], seat_b_text)
            self.assertNotIn("secret_reference_name", seat_b_text)
            self.assertNotIn(str(root), seat_b_text)

            # Approve both seats, sign off, deliver, and verify sanitized delivery manifest!
            for seat, comment in (
                ("A", "PRIVATE_REVIEWER_NOTE_A_DO_NOT_PUT_IN_MANIFEST"),
                ("B", "PRIVATE_REVIEWER_NOTE_B_DO_NOT_PUT_IN_MANIFEST"),
            ):
                tpl_path = pkts / f"seat_{seat.lower()}" / "response_template.json"
                rep = json.loads(tpl_path.read_text(encoding="utf-8"))
                rep["verdict"] = "approve"
                rep["evidence"] = [f"Concrete visual detail verified cleanly ({comment})."]
                rep["summary"] = comment
                rep_file = pkts / f"seat_{seat.lower()}" / "done.json"
                rep_file.write_text(json.dumps(rep), encoding="utf-8")
                p_sub, _ = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_file), "--json")
                self.assertEqual(p_sub.returncode, 0)

            run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "blind-sep", "--json")
            run_cli("signoff", "--workspace", str(ws), "--task", "blind-sep", "--signer", "author", "--confirm", "--json")
            dlv = root / "clean_delivery"
            p_dlv, _ = run_cli("deliver", "--workspace", str(ws), "--task", "blind-sep", "--out", str(dlv), "--json")
            self.assertEqual(p_dlv.returncode, 0)

            manifest_text = (dlv / "manifest.json").read_text(encoding="utf-8")
            self.assertNotIn(seat_a_packet["receipt_code"], manifest_text)
            self.assertNotIn(seat_b_packet["receipt_code"], manifest_text)
            self.assertNotIn("PRIVATE_REVIEWER_NOTE_A", manifest_text)
            self.assertNotIn("PRIVATE_REVIEWER_NOTE_B", manifest_text)
            self.assertNotIn("secret_candidate_name", manifest_text)
            self.assertNotIn(str(root), manifest_text)

    def test_receipt_security_replay_and_restart_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            img1 = make_rgba_png(root / "img1.png", fill=(20, 30, 40, 255))
            img2 = make_rgba_png(root / "img2.png", fill=(20, 30, 80, 255))

            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "sec-t1",
                "--goal", "Test receipts", "--requirement", "Clean fill", "--max-reworks", "2", "--json",
            )
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "sec-t2",
                "--goal", "Other task", "--requirement", "Other req", "--max-reworks", "2", "--json",
            )
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "sec-t1", "--image", str(img1), "--json")

            pkts1 = root / "pkts1"
            run_cli("review", "export", "--workspace", str(ws), "--task", "sec-t1", "--out", str(pkts1), "--json")
            tpl_a = json.loads((pkts1 / "seat_a" / "response_template.json").read_text(encoding="utf-8"))
            tpl_b = json.loads((pkts1 / "seat_b" / "response_template.json").read_text(encoding="utf-8"))

            def submit_obj(obj: dict, extra_args: list[str] | None = None) -> tuple[int, dict | None]:
                f = root / "tmp_rep.json"
                f.write_text(json.dumps(obj), encoding="utf-8")
                cmd = ["review", "submit", "--workspace", str(ws), "--report", str(f), "--json"]
                if extra_args:
                    cmd.extend(extra_args)
                proc, data = run_cli(*cmd)
                return proc.returncode, data

            # 1. Unknown receipt code rejected.
            bad_unknown = dict(tpl_a, receipt_code="SFART-A-000000000000000000000000", verdict="approve", evidence=["Valid visual detail noted."])
            rc, data = submit_obj(bad_unknown)
            self.assertNotEqual(rc, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "unknown_receipt")

            # 2. Cross-seat (Seat A receipt submitted as Seat B) rejected.
            cross_seat = dict(tpl_a, seat="B", verdict="approve", evidence=["Valid visual detail noted."])
            rc, data = submit_obj(cross_seat)
            self.assertNotEqual(rc, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "seat_mismatch")

            # 3. Wrong task guard rejected.
            wrong_task = dict(tpl_a, verdict="approve", evidence=["Valid visual detail noted."])
            rc, data = submit_obj(wrong_task, extra_args=["--task", "sec-t2"])
            self.assertNotEqual(rc, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "task_mismatch")

            # 4. Tampered packet_sha256 rejected.
            tampered_pkt = dict(tpl_a, packet_sha256="f" * 64, verdict="approve", evidence=["Valid visual detail noted."])
            rc, data = submit_obj(tampered_pkt)
            self.assertNotEqual(rc, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "packet_tampered")

            # 5. Tampered subject_rgba_sha256 rejected.
            tampered_img = dict(tpl_a, subject_rgba_sha256="0" * 64, verdict="approve", evidence=["Valid visual detail noted."])
            rc, data = submit_obj(tampered_img)
            self.assertNotEqual(rc, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "candidate_tampered")

            # 6. Valid Seat A submission succeeds.
            valid_a = dict(tpl_a, verdict="reject", evidence=["Background fill appears uneven near left corner."], summary="Reject A")
            rc, data = submit_obj(valid_a)
            self.assertEqual(rc, 0)
            assert data is not None
            self.assertFalse(data["idempotent_replay"])

            # 7. Exact same Seat A replay is idempotent (exit 0, idempotent_replay=True).
            rc, data = submit_obj(valid_a)
            self.assertEqual(rc, 0)
            assert data is not None
            self.assertTrue(data["idempotent_replay"])

            # 8. Same Seat A receipt with DIFFERENT verdict or evidence is rejected (duplicate_conflict)!
            conflict_a = dict(valid_a, verdict="approve")
            rc, data = submit_obj(conflict_a)
            self.assertNotEqual(rc, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "duplicate_conflict")

            # 9. Partial submission restart resumption: status & next show waiting for Seat B; adjudicate fails until Seat B arrives.
            p_st, st = run_cli("status", "--workspace", str(ws), "--task", "sec-t1", "--json")
            self.assertEqual(p_st.returncode, 0)
            assert st is not None
            self.assertEqual(st["active_candidate"]["reviews"]["A"]["status"], "submitted")
            self.assertEqual(st["active_candidate"]["reviews"]["B"]["status"], "active")
            self.assertEqual(st["next_step"]["action"], "submit_missing_reviews")

            p_adj_early, adj_early = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "sec-t1", "--json")
            self.assertNotEqual(p_adj_early.returncode, 0)
            assert adj_early is not None
            self.assertEqual(adj_early["error_code"], "incomplete_reviews")

            # 10. Resume later with Seat B -> adjudicate rejects round 1 -> register img2 (round 2) -> round 1 receipt expires!
            valid_b = dict(tpl_b, verdict="reject", evidence=["Tone is darker than neutral requirement."], summary="Reject B")
            rc, _ = submit_obj(valid_b)
            self.assertEqual(rc, 0)
            p_adj, _ = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "sec-t1", "--json")
            self.assertEqual(p_adj.returncode, 0)

            run_cli("candidate", "register", "--workspace", str(ws), "--task", "sec-t1", "--image", str(img2), "--json")
            # Round 1 receipt code MUST now be rejected as expired!
            rc, data = submit_obj(valid_a)
            self.assertNotEqual(rc, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "expired_receipt")

    def test_disagreement_and_missing_evidence_never_silently_pass(self) -> None:
        # Unit-level check of evidence quality including "looks similar but shouldn't trigger"
        # and "should trigger with different phrasing/forms".
        ok1, _, _ = evaluate_evidence(["Looks okay around the brass rim and the emblem stays crisp"])
        self.assertTrue(ok1)
        ok2, _, _ = evaluate_evidence(["pass check: silhouette edges read sharply at small scale"])
        self.assertTrue(ok2)
        ok3, _, _ = evaluate_evidence(["提手加粗比例协调，灯罩徽记完整无缺"])
        self.assertTrue(ok3)

        for weak in (
            [],
            ["   "],
            ["ok"],
            ["OK!"],
            ["LGTM"],
            ["looks good."],
            ["N/A"],
            ["通过"],
            ["好"],
            ["无"],
        ):
            suff, issue, _ = evaluate_evidence(weak)
            self.assertFalse(suff, f"Weak evidence {weak!r} should be flagged insufficient")
            self.assertTrue(issue.startswith("missing_evidence"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            img1 = make_rgba_png(root / "img1.png", fill=(40, 60, 80, 255))
            img2 = make_rgba_png(root / "img2.png", fill=(50, 70, 90, 255))

            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "hold-test",
                "--goal", "Verify no silent pass", "--requirement", "Clean color",
                "--max-reworks", "3", "--json",
            )

            # Scenario A: Seat disagreement (A approve, B reject) -> needs_human_check, signoff MUST FAIL.
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "hold-test", "--image", str(img1), "--json")
            pkts1 = root / "pkts1"
            run_cli("review", "export", "--workspace", str(ws), "--task", "hold-test", "--out", str(pkts1), "--json")
            for seat, verdict, ev in (
                ("A", "approve", ["Silhouette reads cleanly without surface artifacts."]),
                ("B", "reject", ["Color contrast is weaker than the confirmed requirement."]),
            ):
                tpl = json.loads((pkts1 / f"seat_{seat.lower()}" / "response_template.json").read_text(encoding="utf-8"))
                tpl["verdict"] = verdict
                tpl["evidence"] = ev
                tpl["summary"] = f"Seat {seat}"
                rf = pkts1 / f"seat_{seat.lower()}" / "sub.json"
                rf.write_text(json.dumps(tpl), encoding="utf-8")
                run_cli("review", "submit", "--workspace", str(ws), "--report", str(rf), "--json")

            proc, adj = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "hold-test", "--json")
            self.assertEqual(proc.returncode, 0)
            assert adj is not None
            self.assertEqual(adj["adjudication"]["outcome"], "needs_human_check")
            self.assertIn("seat_disagreement", adj["adjudication"]["reasons"])

            p_sign, sdata = run_cli(
                "signoff", "--workspace", str(ws), "--task", "hold-test",
                "--signer", "author", "--confirm", "--json",
            )
            self.assertNotEqual(p_sign.returncode, 0)
            assert sdata is not None
            self.assertEqual(sdata["error_code"], "not_approved_for_signoff")

            # Resolve hold back to rework cleanly.
            p_res, _ = run_cli(
                "review", "resolve-hold", "--workspace", str(ws), "--task", "hold-test",
                "--decision", "reject", "--reason", "Sending back for contrast tweak", "--json",
            )
            self.assertEqual(p_res.returncode, 0)

            # Scenario B: Both seats approve, BUT Seat B submitted empty/rubber-stamp evidence ["LGTM"] -> needs_human_check!
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "hold-test", "--image", str(img2), "--json")
            pkts2 = root / "pkts2"
            run_cli("review", "export", "--workspace", str(ws), "--task", "hold-test", "--out", str(pkts2), "--json")
            for seat, ev in (
                ("A", ["Clean balanced edges and consistent fill across canvas."]),
                ("B", ["LGTM"]),  # Insufficient rubber-stamp evidence!
            ):
                tpl = json.loads((pkts2 / f"seat_{seat.lower()}" / "response_template.json").read_text(encoding="utf-8"))
                tpl["verdict"] = "approve"
                tpl["evidence"] = ev
                tpl["summary"] = "ok"
                rf = pkts2 / f"seat_{seat.lower()}" / "sub.json"
                rf.write_text(json.dumps(tpl), encoding="utf-8")
                run_cli("review", "submit", "--workspace", str(ws), "--report", str(rf), "--json")

            proc, adj2 = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "hold-test", "--json")
            self.assertEqual(proc.returncode, 0)
            assert adj2 is not None
            self.assertEqual(adj2["adjudication"]["outcome"], "needs_human_check")
            self.assertIn("missing_evidence_seat_b", adj2["adjudication"]["reasons"])

            p_sign2, _ = run_cli(
                "signoff", "--workspace", str(ws), "--task", "hold-test",
                "--signer", "author", "--confirm", "--json",
            )
            self.assertNotEqual(p_sign2.returncode, 0)

    def test_reissue_expires_old_packets_and_direct_cli_flags_work(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            img = make_rgba_png(root / "img.png", fill=(45, 55, 65, 255))
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "reissue-t",
                "--goal", "Test reissue", "--requirement", "Uniform tone",
                "--max-reworks", "1", "--json",
            )
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "reissue-t", "--image", str(img), "--json")

            pkts1 = root / "pkts_b1"
            p1, d1 = run_cli("review", "export", "--workspace", str(ws), "--task", "reissue-t", "--out", str(pkts1), "--json")
            self.assertEqual(p1.returncode, 0)
            assert d1 is not None

            # Re-export without --reissue MUST fail so open packets aren't silently dropped.
            pkts_dup = root / "pkts_dup"
            p_dup, d_dup = run_cli("review", "export", "--workspace", str(ws), "--task", "reissue-t", "--out", str(pkts_dup), "--json")
            self.assertNotEqual(p_dup.returncode, 0)
            assert d_dup is not None
            self.assertEqual(d_dup["error_code"], "packets_already_exported")
            self.assertFalse(pkts_dup.exists())

            # Re-export WITH --reissue expires batch 1 and issues batch 2.
            pkts2 = root / "pkts_b2"
            p2, d2 = run_cli("review", "export", "--workspace", str(ws), "--task", "reissue-t", "--out", str(pkts2), "--reissue", "--json")
            self.assertEqual(p2.returncode, 0)
            assert d2 is not None
            self.assertEqual(d2["export_batch"], 2)

            # Batch 1 Seat A receipt via direct CLI flags MUST be rejected as expired.
            p_old, d_old = run_cli(
                "review", "submit", "--workspace", str(ws), "--task", "reissue-t",
                "--seat", "A",
                "--receipt", d1["seats"]["A"]["receipt_code"],
                "--packet-sha256", d1["seats"]["A"]["packet_sha256"],
                "--verdict", "approve",
                "--evidence", "Batch 1 observation should fail because expired.",
                "--summary", "Old batch",
                "--json",
            )
            self.assertNotEqual(p_old.returncode, 0)
            assert d_old is not None
            self.assertEqual(d_old["error_code"], "expired_receipt")

            # Batch 2 Seat A & Seat B via direct CLI flags succeed and adjudicate cleanly.
            for seat in ("A", "B"):
                p_new, _ = run_cli(
                    "review", "submit", "--workspace", str(ws), "--task", "reissue-t",
                    "--seat", seat,
                    "--receipt", d2["seats"][seat]["receipt_code"],
                    "--packet-sha256", d2["seats"][seat]["packet_sha256"],
                    "--verdict", "approve",
                    "--evidence", f"Batch 2 Seat {seat} verified uniform slate tone clearly.",
                    "--summary", f"Seat {seat} ok",
                    "--json",
                )
                self.assertEqual(p_new.returncode, 0)

            p_adj, d_adj = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "reissue-t", "--json")
            self.assertEqual(p_adj.returncode, 0)
            assert d_adj is not None
            self.assertEqual(d_adj["adjudication"]["outcome"], "approved_for_signoff")

            # Workspace list status and next commands work cleanly.
            p_list, d_list = run_cli("status", "--workspace", str(ws), "--json")
            self.assertEqual(p_list.returncode, 0)
            assert d_list is not None
            self.assertEqual(d_list["task_count"], 1)

            p_next, d_next = run_cli("next", "--workspace", str(ws), "--task", "reissue-t", "--json")
            self.assertEqual(p_next.returncode, 0)
            assert d_next is not None
            self.assertEqual(d_next["next_step"]["action"], "signoff")

    def test_reissue_preserves_submitted_seat_veto_and_blocks_full_reissue_2d(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            img = make_rgba_png(root / "img.png", fill=(45, 55, 65, 255))
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "veto-keep",
                "--goal", "Ensure reissue never washes away submitted veto",
                "--requirement", "Clean uniform fill", "--max-reworks", "2", "--json",
            )
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "veto-keep", "--image", str(img), "--json")

            pkts1 = root / "pkts1"
            p1, d1 = run_cli("review", "export", "--workspace", str(ws), "--task", "veto-keep", "--out", str(pkts1), "--json")
            self.assertEqual(p1.returncode, 0)
            assert d1 is not None

            # Seat A submits REJECT.
            tpl_a = json.loads((pkts1 / "seat_a" / "response_template.json").read_text(encoding="utf-8"))
            tpl_a["verdict"] = "reject"
            tpl_a["evidence"] = ["Visible uneven edge defect along top-left silhouette."]
            tpl_a["summary"] = "Seat A veto"
            rep_a = root / "seat_a_reject.json"
            rep_a.write_text(json.dumps(tpl_a), encoding="utf-8")
            p_sub_a, d_sub_a = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_a), "--json")
            self.assertEqual(p_sub_a.returncode, 0)
            assert d_sub_a is not None
            self.assertFalse(d_sub_a["idempotent_replay"])

            # Reissue while Seat A is submitted and Seat B is still active -> ONLY Seat B is reissued!
            pkts2 = root / "pkts2"
            p2, d2 = run_cli(
                "review", "export", "--workspace", str(ws),
                "--task", "veto-keep", "--out", str(pkts2), "--reissue", "--json",
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            assert d2 is not None
            self.assertEqual(d2["exported_seats"], ["B"])
            self.assertEqual(d2["preserved_submitted_seats"], ["A"])
            self.assertNotIn("A", d2["seats"])
            self.assertIn("B", d2["seats"])
            self.assertFalse((pkts2 / "seat_a").exists())
            self.assertTrue((pkts2 / "seat_b" / "response_template.json").is_file())

            # Seat A original receipt remains permanently valid (idempotent replay succeeds, conflicting change rejected)!
            p_rep_a, d_rep_a = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_a), "--json")
            self.assertEqual(p_rep_a.returncode, 0)
            assert d_rep_a is not None
            self.assertTrue(d_rep_a["idempotent_replay"])

            conflict_a = dict(tpl_a, verdict="approve")
            rep_a_conf = root / "seat_a_conflict.json"
            rep_a_conf.write_text(json.dumps(conflict_a), encoding="utf-8")
            p_conf_a, d_conf_a = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_a_conf), "--json")
            self.assertNotEqual(p_conf_a.returncode, 0)
            assert d_conf_a is not None
            self.assertEqual(d_conf_a["error_code"], "duplicate_conflict")

            # Old Seat B (batch 1) receipt MUST now be expired!
            tpl_b_old = json.loads((pkts1 / "seat_b" / "response_template.json").read_text(encoding="utf-8"))
            tpl_b_old["verdict"] = "approve"
            tpl_b_old["evidence"] = ["Old batch B submission should fail because expired."]
            tpl_b_old["summary"] = "Old B"
            rep_b_old = root / "seat_b_old.json"
            rep_b_old.write_text(json.dumps(tpl_b_old), encoding="utf-8")
            p_old_b, d_old_b = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_b_old), "--json")
            self.assertNotEqual(p_old_b.returncode, 0)
            assert d_old_b is not None
            self.assertEqual(d_old_b["error_code"], "expired_receipt")

            # New Seat B (batch 2) submits APPROVE.
            tpl_b_new = json.loads((pkts2 / "seat_b" / "response_template.json").read_text(encoding="utf-8"))
            tpl_b_new["verdict"] = "approve"
            tpl_b_new["evidence"] = ["Tone matches neutral requirement evenly across canvas."]
            tpl_b_new["summary"] = "Seat B approve"
            rep_b_new = root / "seat_b_new.json"
            rep_b_new.write_text(json.dumps(tpl_b_new), encoding="utf-8")
            p_new_b, _ = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_b_new), "--json")
            self.assertEqual(p_new_b.returncode, 0)

            # Once BOTH seats have submitted, --reissue MUST BE REFUSED outright!
            pkts3 = root / "pkts3"
            p3, d3 = run_cli(
                "review", "export", "--workspace", str(ws),
                "--task", "veto-keep", "--out", str(pkts3), "--reissue", "--json",
            )
            self.assertNotEqual(p3.returncode, 0)
            assert d3 is not None
            self.assertEqual(d3["error_code"], "all_seats_already_submitted")
            self.assertFalse(pkts3.exists())

            # Adjudication MUST see Seat A's preserved REJECT + Seat B's APPROVE -> needs_human_check!
            p_adj, d_adj = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "veto-keep", "--json")
            self.assertEqual(p_adj.returncode, 0)
            assert d_adj is not None
            self.assertEqual(d_adj["adjudication"]["outcome"], "needs_human_check")
            self.assertIn("seat_disagreement", d_adj["adjudication"]["reasons"])
            self.assertEqual(d_adj["adjudication"]["seats"]["A"]["verdict"], "reject")
            self.assertEqual(d_adj["adjudication"]["seats"]["B"]["verdict"], "approve")

            # Signoff MUST fail!
            p_sign, d_sign = run_cli(
                "signoff", "--workspace", str(ws), "--task", "veto-keep",
                "--signer", "author", "--confirm", "--json",
            )
            self.assertNotEqual(p_sign.returncode, 0)
            assert d_sign is not None
            self.assertEqual(d_sign["error_code"], "not_approved_for_signoff")

    def test_repeated_adjudicate_cannot_overwrite_resolve_hold_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            img = make_rgba_png(root / "img.png", fill=(70, 80, 90, 255))
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "hold-lock",
                "--goal", "Lock human hold resolution", "--requirement", "Clean tone",
                "--max-reworks", "2", "--json",
            )
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "hold-lock", "--image", str(img), "--json")
            pkts = root / "pkts"
            run_cli("review", "export", "--workspace", str(ws), "--task", "hold-lock", "--out", str(pkts), "--json")

            for seat, verdict in (("A", "approve"), ("B", "reject")):
                tpl = json.loads((pkts / f"seat_{seat.lower()}" / "response_template.json").read_text(encoding="utf-8"))
                tpl["verdict"] = verdict
                tpl["evidence"] = [f"Seat {seat} detailed visual check observation recorded."]
                tpl["summary"] = f"Seat {seat}"
                rf = pkts / f"seat_{seat.lower()}" / "done.json"
                rf.write_text(json.dumps(tpl), encoding="utf-8")
                p_s, _ = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rf), "--json")
                self.assertEqual(p_s.returncode, 0)

            p_adj1, d_adj1 = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "hold-lock", "--json")
            self.assertEqual(p_adj1.returncode, 0)
            assert d_adj1 is not None
            self.assertEqual(d_adj1["adjudication"]["outcome"], "needs_human_check")

            p_res, d_res = run_cli(
                "review", "resolve-hold", "--workspace", str(ws), "--task", "hold-lock",
                "--decision", "reject", "--reason", "Author confirmed rework needed", "--json",
            )
            self.assertEqual(p_res.returncode, 0)
            assert d_res is not None
            self.assertEqual(d_res["status"], "rejected")
            self.assertEqual(d_res["task_status"], "needs_revision")

            # Repeating adjudicate MUST FAIL and MUST NOT overwrite resolve-hold!
            p_adj2, d_adj2 = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "hold-lock", "--json")
            self.assertNotEqual(p_adj2.returncode, 0)
            assert d_adj2 is not None
            self.assertEqual(d_adj2["error_code"], "human_hold_already_resolved")

            p_st, st = run_cli("status", "--workspace", str(ws), "--task", "hold-lock", "--json")
            self.assertEqual(p_st.returncode, 0)
            assert st is not None
            self.assertEqual(st["status"], "needs_revision")
            self.assertEqual(st["active_candidate"]["status"], "rejected")
            self.assertEqual(
                st["active_candidate"]["adjudication"]["human_hold_resolution"]["decision"],
                "reject",
            )

    def test_malformed_json_review_report_fields_return_structured_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            img = make_rgba_png(root / "img.png", fill=(40, 50, 60, 255))
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "malformed-rep",
                "--goal", "Reject malformed report JSON", "--requirement", "Clean fill",
                "--max-reworks", "1", "--json",
            )
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "malformed-rep", "--image", str(img), "--json")
            pkts = root / "pkts"
            run_cli("review", "export", "--workspace", str(ws), "--task", "malformed-rep", "--out", str(pkts), "--json")
            base_tpl = json.loads((pkts / "seat_a" / "response_template.json").read_text(encoding="utf-8"))
            base_tpl["verdict"] = "approve"
            base_tpl["evidence"] = ["Detailed visual observation for valid baseline fields."]
            base_tpl["summary"] = "Clean"

            bad_cases: list[tuple[str, dict, str]] = [
                ("non_str_subject_rgba_int", dict(base_tpl, subject_rgba_sha256=12345), "invalid_subject_rgba_sha256"),
                ("non_str_subject_rgba_list", dict(base_tpl, subject_rgba_sha256=["abc"]), "invalid_subject_rgba_sha256"),
                ("non_str_subject_rgba_bool", dict(base_tpl, subject_rgba_sha256=True), "invalid_subject_rgba_sha256"),
                ("non_str_seat", dict(base_tpl, seat=["A"]), "invalid_seat"),
                ("null_seat", dict(base_tpl, seat=None), "invalid_seat"),
                ("non_str_receipt", dict(base_tpl, receipt_code=999), "invalid_receipt_code"),
                ("non_str_packet_sha", dict(base_tpl, packet_sha256={"h": "x"}), "invalid_packet_sha256"),
                ("non_str_verdict", dict(base_tpl, verdict=["approve"]), "invalid_verdict"),
                ("non_list_evidence", dict(base_tpl, evidence="looks clean"), "invalid_evidence_format"),
                ("non_str_evidence_item", dict(base_tpl, evidence=[123]), "invalid_evidence_item"),
                ("non_str_summary", dict(base_tpl, summary=42), "invalid_summary"),
                ("non_list_issues", dict(base_tpl, issues="none"), "invalid_issues_format"),
                ("null_issues", dict(base_tpl, issues=None), "invalid_issues_format"),
                ("non_str_reviewer", dict(base_tpl, reviewer_label=7), "invalid_reviewer_label"),
                ("non_str_scope", dict(base_tpl, scope=123), "invalid_scope"),
            ]
            for name, payload, expected_code in bad_cases:
                rf = root / f"{name}.json"
                rf.write_text(json.dumps(payload), encoding="utf-8")
                proc, data = run_cli(
                    "review", "submit", "--workspace", str(ws), "--report", str(rf), "--json"
                )
                self.assertEqual(proc.returncode, 2, f"{name}: stderr={proc.stderr}")
                self.assertNotIn("Traceback", proc.stderr)
                assert data is not None
                self.assertEqual(data["error_code"], expected_code, f"{name}: got {data}")

    def test_exported_packet_integrity_verification_reissue_and_no_abs_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            ref = make_rgba_png(root / "ref.png", size=(32, 32), fill=(30, 50, 70, 255))
            cand = make_rgba_png(
                root / "cand.png",
                size=(32, 32),
                fill=(30, 50, 70, 255),
                patches=[((4, 4, 16, 16), (220, 170, 50, 255))],
            )
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "pkt-int",
                "--goal", "Verify exported packet integrity", "--reference", str(ref),
                "--requirement", "Warm square in center", "--max-reworks", "2", "--json",
            )
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "pkt-int", "--image", str(cand), "--json")

            pkts1 = root / "pkts1"
            p_exp, d_exp = run_cli(
                "review", "export", "--workspace", str(ws), "--task", "pkt-int",
                "--out", str(pkts1), "--json",
            )
            self.assertEqual(p_exp.returncode, 0)
            assert d_exp is not None
            # Public export output and packet files MUST NOT contain absolute paths or identity verification claims.
            self.assertNotIn(str(root), p_exp.stdout)
            for seat_name in ("seat_a", "seat_b"):
                for fname in ("packet.json", "response_template.json", "REVIEW_INSTRUCTIONS.md"):
                    txt = (pkts1 / seat_name / fname).read_text(encoding="utf-8")
                    self.assertNotIn(str(root), txt)
                inst_txt = (pkts1 / seat_name / "REVIEW_INSTRUCTIONS.md").read_text(encoding="utf-8")
                self.assertIn("not** verify reviewer identity", inst_txt)
                pkt_txt = (pkts1 / seat_name / "packet.json").read_text(encoding="utf-8")
                self.assertIn("Does not verify reviewer identity", pkt_txt)

            # Local private SQLite records exported_seat_dir and exported_manifest_json.
            conn = sqlite3.connect(str(ws / "sfart.db"))
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT seat, exported_seat_dir, exported_manifest_json FROM review_packets WHERE task_id = 'pkt-int' ORDER BY seat"
            ).fetchall()
            conn.close()
            self.assertEqual(len(rows), 2)
            self.assertEqual(Path(rows[0]["exported_seat_dir"]), (pkts1 / "seat_a").resolve())
            self.assertEqual(Path(rows[1]["exported_seat_dir"]), (pkts1 / "seat_b").resolve())

            # Seat A submits cleanly while its packet is intact.
            tpl_a = json.loads((pkts1 / "seat_a" / "response_template.json").read_text(encoding="utf-8"))
            tpl_a["verdict"] = "approve"
            tpl_a["evidence"] = ["Warm center patch reads sharply against cool background."]
            tpl_a["summary"] = "Seat A ok"
            rep_a = root / "rep_a.json"
            rep_a.write_text(json.dumps(tpl_a), encoding="utf-8")
            p_sa, _ = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_a), "--json")
            self.assertEqual(p_sa.returncode, 0)

            tpl_b = json.loads((pkts1 / "seat_b" / "response_template.json").read_text(encoding="utf-8"))
            tpl_b["verdict"] = "approve"
            tpl_b["evidence"] = ["Matches reference_01.png outside center warm patch."]
            tpl_b["summary"] = "Seat B ok"
            rep_b = root / "rep_b.json"
            rep_b.write_text(json.dumps(tpl_b), encoding="utf-8")

            b_pkt_path = pkts1 / "seat_b" / "packet.json"
            b_subj_path = pkts1 / "seat_b" / "subject.png"
            b_ref_path = pkts1 / "seat_b" / "reference_01.png"
            orig_b_pkt = b_pkt_path.read_bytes()
            orig_b_subj = b_subj_path.read_bytes()
            orig_b_ref = b_ref_path.read_bytes()

            # 1. Tamper Seat B packet.json -> rejected without leaking absolute paths.
            tampered_pkt = json.loads(orig_b_pkt.decode("utf-8"))
            tampered_pkt["neutral_requirements"] = ["TAMPERED REQUIREMENT"]
            b_pkt_path.write_text(json.dumps(tampered_pkt, indent=2), encoding="utf-8")
            p_tb1, d_tb1 = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_b), "--json")
            self.assertNotEqual(p_tb1.returncode, 0)
            self.assertNotIn(str(root), p_tb1.stdout)
            self.assertNotIn(str(root), p_tb1.stderr)
            assert d_tb1 is not None
            self.assertEqual(d_tb1["error_code"], "exported_packet_tampered")
            b_pkt_path.write_bytes(orig_b_pkt)

            # 2. Tamper Seat B subject.png -> rejected without leaking absolute paths.
            make_rgba_png(b_subj_path, size=(32, 32), fill=(255, 0, 0, 255))
            p_tb2, d_tb2 = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_b), "--json")
            self.assertNotEqual(p_tb2.returncode, 0)
            self.assertNotIn(str(root), p_tb2.stdout)
            assert d_tb2 is not None
            self.assertEqual(d_tb2["error_code"], "exported_packet_tampered")
            b_subj_path.write_bytes(orig_b_subj)

            # 3. Tamper Seat B reference_01.png -> rejected without leaking absolute paths.
            make_rgba_png(b_ref_path, size=(32, 32), fill=(0, 255, 0, 255))
            p_tb3, d_tb3 = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_b), "--json")
            self.assertNotEqual(p_tb3.returncode, 0)
            self.assertNotIn(str(root), p_tb3.stdout)
            assert d_tb3 is not None
            self.assertEqual(d_tb3["error_code"], "exported_packet_tampered")

            # 4. Delete Seat B reference_01.png -> rejected as missing, without leaking absolute paths.
            b_ref_path.unlink()
            p_tb4, d_tb4 = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_b), "--json")
            self.assertNotEqual(p_tb4.returncode, 0)
            self.assertNotIn(str(root), p_tb4.stdout)
            assert d_tb4 is not None
            self.assertEqual(d_tb4["error_code"], "exported_packet_missing")

            # 5. Reissue ONLY unsubmitted Seat B while leaving submitted Seat A untouched!
            pkts2 = root / "pkts2"
            p_re, d_re = run_cli(
                "review", "export", "--workspace", str(ws), "--task", "pkt-int",
                "--out", str(pkts2), "--reissue", "--json",
            )
            self.assertEqual(p_re.returncode, 0, p_re.stderr)
            assert d_re is not None
            self.assertEqual(d_re["exported_seats"], ["B"])
            self.assertEqual(d_re["preserved_submitted_seats"], ["A"])
            self.assertFalse((pkts2 / "seat_a").exists())
            self.assertTrue((pkts2 / "seat_b" / "reference_01.png").is_file())

            # Submit reissued Seat B -> succeeds and adjudicates with preserved Seat A vote!
            tpl_b2 = json.loads((pkts2 / "seat_b" / "response_template.json").read_text(encoding="utf-8"))
            tpl_b2["verdict"] = "approve"
            tpl_b2["evidence"] = ["Reissued packet verified: center warm patch matches requirement cleanly."]
            tpl_b2["summary"] = "Seat B ok after reissue"
            rep_b2 = root / "rep_b2.json"
            rep_b2.write_text(json.dumps(tpl_b2), encoding="utf-8")
            p_sb2, _ = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rep_b2), "--json")
            self.assertEqual(p_sb2.returncode, 0, p_sb2.stderr)

            p_adj, d_adj = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "pkt-int", "--json")
            self.assertEqual(p_adj.returncode, 0)
            assert d_adj is not None
            self.assertEqual(d_adj["adjudication"]["outcome"], "approved_for_signoff")

    def test_report_template_requires_explicit_scope_and_subject_rgba_while_cli_flags_keep_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            img = make_rgba_png(root / "img.png", size=(16, 16), fill=(40, 50, 60, 255))
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "tpl-strict",
                "--goal", "Strict report template checks", "--requirement", "Clean fill",
                "--max-reworks", "1", "--json",
            )
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "tpl-strict", "--image", str(img), "--json")
            pkts = root / "pkts"
            run_cli("review", "export", "--workspace", str(ws), "--task", "tpl-strict", "--out", str(pkts), "--json")
            base_tpl = json.loads((pkts / "seat_a" / "response_template.json").read_text(encoding="utf-8"))
            base_tpl["verdict"] = "approve"
            base_tpl["evidence"] = ["Uniform cool slate fill verified at 100% view size."]
            base_tpl["summary"] = "Clean"

            # Missing, null, or empty scope / subject_rgba_sha256 MUST fail on --report!
            missing_scope = {k: v for k, v in base_tpl.items() if k != "scope"}
            missing_subj = {k: v for k, v in base_tpl.items() if k != "subject_rgba_sha256"}
            strict_cases: list[tuple[str, dict, int, str]] = [
                ("missing_scope", missing_scope, 2, "missing_scope"),
                ("null_scope", dict(base_tpl, scope=None), 2, "missing_scope"),
                ("empty_scope", dict(base_tpl, scope=""), 2, "missing_scope"),
                ("whitespace_scope", dict(base_tpl, scope="   "), 2, "missing_scope"),
                ("wrong_scope", dict(base_tpl, scope="3d_render"), 1, "scope_mismatch"),
                ("missing_subject_rgba", missing_subj, 2, "missing_subject_rgba_sha256"),
                ("null_subject_rgba", dict(base_tpl, subject_rgba_sha256=None), 2, "missing_subject_rgba_sha256"),
                ("empty_subject_rgba", dict(base_tpl, subject_rgba_sha256=""), 2, "missing_subject_rgba_sha256"),
                ("whitespace_subject_rgba", dict(base_tpl, subject_rgba_sha256="  "), 2, "missing_subject_rgba_sha256"),
            ]
            for name, payload, expected_rc, expected_code in strict_cases:
                rf = root / f"{name}.json"
                rf.write_text(json.dumps(payload), encoding="utf-8")
                p_bad, d_bad = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rf), "--json")
                self.assertEqual(p_bad.returncode, expected_rc, f"{name}: got rc={p_bad.returncode} {d_bad}")
                assert d_bad is not None
                self.assertEqual(d_bad["error_code"], expected_code, f"{name}: got {d_bad}")

            # Direct CLI flags WITHOUT --subject-rgba-sha256 keep existing optional rules and succeed!
            p_cli, d_cli = run_cli(
                "review", "submit", "--workspace", str(ws), "--task", "tpl-strict",
                "--seat", "A", "--receipt", base_tpl["receipt_code"],
                "--packet-sha256", base_tpl["packet_sha256"],
                "--verdict", "approve",
                "--evidence", "Direct CLI flag submission with clean uniform fill.",
                "--summary", "Direct ok", "--json",
            )
            self.assertEqual(p_cli.returncode, 0, p_cli.stderr)
            assert d_cli is not None
            self.assertTrue(d_cli["evidence_sufficient"])

    def test_explicit_evidence_denials_rejected_and_two_evidenceless_rejects_hold(self) -> None:
        # 1. Unit tests covering both "该命中但写法不同" (explicit denials) and "像但不该命中" (real observations).
        denial_samples = [
            "没有证据",
            "无证据",
            "没有提供任何有效视觉证据。",
            "目前暂无具体证据",
            "证据：无",
            "证据缺失",
            "No evidence provided.",
            "  no   concrete   evidence   was   provided!  ",
            "There is no supporting evidence available yet.",
            "Evidence: not provided",
            "Without any evidence",
        ]
        for sample in denial_samples:
            ok, issue, _ = evaluate_evidence([sample])
            self.assertFalse(ok, f"Denial should NOT pass as valid evidence: {sample!r}")
            self.assertEqual(issue, "missing_evidence_insufficient")

        lookalike_valid_samples = [
            "No evidence of pixel bleeding or jagged seams around the brass handle.",
            "No visual artifacts visible on the crimson emblem; rim highlights remain crisp.",
            "灯罩外侧没有发现任何噪点，深红菱形徽记边缘清晰完整。",
            "提手边缘无锯齿，对比参考图没有缺失结构细节。",
        ]
        for sample in lookalike_valid_samples:
            ok, issue, _ = evaluate_evidence([sample])
            self.assertTrue(ok, f"Substantive lookalike observation SHOULD pass: {sample!r}")
            self.assertEqual(issue, "")

        # 2. End-to-end: two evidence-less rejects (denial strings) -> needs_human_check (NOT rejected)!
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            base = make_rgba_png(root / "base.png", size=(32, 32), fill=(30, 40, 50, 255))
            clean_cand = make_rgba_png(
                root / "clean_cand.png",
                size=(32, 32),
                fill=(30, 40, 50, 255),
                patches=[((2, 2, 10, 10), (220, 180, 60, 255))],
            )
            violating_cand = make_rgba_png(
                root / "violating_cand.png",
                size=(32, 32),
                fill=(30, 40, 50, 255),
                patches=[
                    ((2, 2, 10, 10), (220, 180, 60, 255)),
                    ((22, 22, 26, 26), (255, 0, 0, 255)),  # outside edit_rect!
                ],
            )
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "ev-deny",
                "--goal", "Test denial evidence adjudication",
                "--baseline", str(base), "--edit-rect", "2,2,8,8",
                "--requirement", "Warm handle inside edit_rect",
                "--max-reworks", "3", "--json",
            )
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "ev-deny", "--image", str(clean_cand), "--json")
            pkts1 = root / "pkts1"
            run_cli("review", "export", "--workspace", str(ws), "--task", "ev-deny", "--out", str(pkts1), "--json")

            for seat, ev_list in (("A", ["没有证据"]), ("B", ["No evidence provided."])):
                tpl = json.loads((pkts1 / f"seat_{seat.lower()}" / "response_template.json").read_text(encoding="utf-8"))
                tpl["verdict"] = "reject"
                tpl["evidence"] = ev_list
                tpl["summary"] = "Reject without real evidence"
                rf = root / f"deny_{seat}.json"
                rf.write_text(json.dumps(tpl), encoding="utf-8")
                p_s, d_s = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rf), "--json")
                self.assertEqual(p_s.returncode, 0)
                assert d_s is not None
                self.assertFalse(d_s["evidence_sufficient"])

            p_adj1, d_adj1 = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "ev-deny", "--json")
            self.assertEqual(p_adj1.returncode, 0)
            assert d_adj1 is not None
            self.assertEqual(d_adj1["adjudication"]["outcome"], "needs_human_check")
            self.assertIn("missing_evidence_seat_a", d_adj1["adjudication"]["reasons"])
            self.assertIn("missing_evidence_seat_b", d_adj1["adjudication"]["reasons"])

            # 3. Deterministic protected-region violation STILL hard-rejects even when both votes lack evidence!
            run_cli(
                "review", "resolve-hold", "--workspace", str(ws), "--task", "ev-deny",
                "--decision", "reject", "--reason", "Testing deterministic violation round", "--json",
            )
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "ev-deny", "--image", str(violating_cand), "--json")
            pkts2 = root / "pkts2"
            run_cli("review", "export", "--workspace", str(ws), "--task", "ev-deny", "--out", str(pkts2), "--json")
            for seat, ev_list in (("A", ["没有证据"]), ("B", ["No evidence provided."])):
                tpl = json.loads((pkts2 / f"seat_{seat.lower()}" / "response_template.json").read_text(encoding="utf-8"))
                tpl["verdict"] = "reject"
                tpl["evidence"] = ev_list
                tpl["summary"] = "No evidence"
                rf = root / f"deny_viol_{seat}.json"
                rf.write_text(json.dumps(tpl), encoding="utf-8")
                self.assertEqual(run_cli("review", "submit", "--workspace", str(ws), "--report", str(rf), "--json")[0].returncode, 0)

            p_adj2, d_adj2 = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "ev-deny", "--json")
            self.assertEqual(p_adj2.returncode, 0)
            assert d_adj2 is not None
            self.assertEqual(d_adj2["adjudication"]["outcome"], "rejected")
            self.assertIn("protected_region_violation", d_adj2["adjudication"]["reasons"])

    def test_strict_report_json_rejects_duplicate_keys_and_denial_evidence_regressions(self) -> None:
        # 1. Portable default PATH uses os.defpath when PATH is unset or empty.
        with mock.patch.dict(os.environ, {}, clear=True):
            env_unset = clean_subprocess_env()
            self.assertEqual(env_unset["PATH"], os.defpath)
        with mock.patch.dict(os.environ, {"PATH": ""}, clear=True):
            env_empty = clean_subprocess_env()
            self.assertEqual(env_empty["PATH"], os.defpath)

        # 2. Explicit regression for "没有任何证据" and "No evidence provided." plus lookalikes.
        for denial in ("没有任何证据", "没有任何证据。", "No evidence provided.", "no evidence provided"):
            ok, issue, _ = evaluate_evidence([denial])
            self.assertFalse(ok, f"Denial must NOT count as evidence: {denial!r}")
            self.assertEqual(issue, "missing_evidence_insufficient")
        for valid_obs in (
            "灯罩区域没有任何噪点或瑕疵，提手边缘轮廓清晰。",
            "No evidence of color bleed or seam artifacts on the handle.",
        ):
            ok, issue, _ = evaluate_evidence([valid_obs])
            self.assertTrue(ok, f"Substantive observation should pass: {valid_obs!r}")
            self.assertEqual(issue, "")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            img = make_rgba_png(root / "img.png", size=(16, 16), fill=(40, 60, 80, 255))
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "strict-json",
                "--goal", "Strict report JSON and evidence denial regression",
                "--requirement", "Clean fill", "--max-reworks", "2", "--json",
            )
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "strict-json", "--image", str(img), "--json")
            pkts = root / "pkts"
            run_cli("review", "export", "--workspace", str(ws), "--task", "strict-json", "--out", str(pkts), "--json")

            tpl_a = json.loads((pkts / "seat_a" / "response_template.json").read_text(encoding="utf-8"))
            tpl_b = json.loads((pkts / "seat_b" / "response_template.json").read_text(encoding="utf-8"))

            # 3. Direct unit tests on load_review_report_file for duplicate keys, constants, bad UTF-8.
            dup_verdict_raw = (
                '{'
                f'"scope": "2d", "seat": "A", "receipt_code": "{tpl_a["receipt_code"]}", '
                f'"packet_sha256": "{tpl_a["packet_sha256"]}", '
                f'"subject_rgba_sha256": "{tpl_a["subject_rgba_sha256"]}", '
                '"verdict": "reject", "verdict": "approve", '
                '"evidence": ["Surface reads cleanly with crisp borders."], '
                '"summary": "Conflicting verdict keys"'
                '}'
            )
            dup_verdict_file = root / "dup_verdict.json"
            dup_verdict_file.write_text(dup_verdict_raw, encoding="utf-8")
            with self.assertRaises(ValidationError) as ctx_dup:
                load_review_report_file(dup_verdict_file)
            self.assertEqual(ctx_dup.exception.code, "duplicate_json_key")
            self.assertIn("verdict", ctx_dup.exception.details.get("duplicate_keys", []))

            # Same-value duplicate key & nested duplicate key MUST also be rejected.
            dup_same_file = root / "dup_same.json"
            dup_same_file.write_text('{"seat": "A", "seat": "A", "verdict": "approve"}', encoding="utf-8")
            with self.assertRaises(ValidationError) as ctx_same:
                load_review_report_file(dup_same_file)
            self.assertEqual(ctx_same.exception.code, "duplicate_json_key")

            dup_nested_file = root / "dup_nested.json"
            dup_nested_file.write_text('{"meta": {"x": 1, "x": 2}}', encoding="utf-8")
            with self.assertRaises(ValidationError) as ctx_nest:
                load_review_report_file(dup_nested_file)
            self.assertEqual(ctx_nest.exception.code, "duplicate_json_key")

            # Non-standard JSON constants (NaN / Infinity) & invalid UTF-8 rejected cleanly.
            nan_file = root / "nan_const.json"
            nan_file.write_text('{"verdict": "approve", "score": NaN}', encoding="utf-8")
            with self.assertRaises(ValidationError) as ctx_nan:
                load_review_report_file(nan_file)
            self.assertEqual(ctx_nan.exception.code, "invalid_report_json")

            bad_utf8_file = root / "bad_utf8.json"
            bad_utf8_file.write_bytes(b"\xff\xfe\x00\x01")
            with self.assertRaises(ValidationError) as ctx_utf8:
                load_review_report_file(bad_utf8_file)
            self.assertEqual(ctx_utf8.exception.code, "invalid_report_json")

            # 4. CLI `review submit` rejects conflicting duplicate verdict (cannot overwrite reject with approve).
            p_dup, d_dup = run_cli(
                "review", "submit", "--workspace", str(ws), "--report", str(dup_verdict_file), "--json"
            )
            self.assertEqual(p_dup.returncode, 2)
            self.assertNotIn("Traceback", p_dup.stderr)
            assert d_dup is not None
            self.assertEqual(d_dup["error_code"], "duplicate_json_key")

            # Confirm Seat A was NOT recorded after duplicate-key rejection.
            conn = sqlite3.connect(str(ws / "sfart.db"))
            sub_count = conn.execute("SELECT COUNT(*) FROM review_submissions WHERE task_id = 'strict-json'").fetchone()[0]
            conn.close()
            self.assertEqual(sub_count, 0)

            # 5. End-to-end: both seats approve with "没有任何证据" and "No evidence provided." -> needs_human_check!
            for seat, tpl, denial_ev in (
                ("A", tpl_a, ["没有任何证据"]),
                ("B", tpl_b, ["No evidence provided."]),
            ):
                rep = dict(tpl, verdict="approve", evidence=denial_ev, summary="Claimed approve")
                rf = root / f"approve_denial_{seat}.json"
                rf.write_text(json.dumps(rep, ensure_ascii=False), encoding="utf-8")
                p_sub, d_sub = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rf), "--json")
                self.assertEqual(p_sub.returncode, 0, p_sub.stderr)
                assert d_sub is not None
                self.assertFalse(d_sub["evidence_sufficient"])

            p_adj, d_adj = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "strict-json", "--json")
            self.assertEqual(p_adj.returncode, 0)
            assert d_adj is not None
            self.assertEqual(d_adj["adjudication"]["outcome"], "needs_human_check")
            self.assertIn("missing_evidence_seat_a", d_adj["adjudication"]["reasons"])
            self.assertIn("missing_evidence_seat_b", d_adj["adjudication"]["reasons"])


if __name__ == "__main__":
    unittest.main()
