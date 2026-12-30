"""Tests for replayable offline generation handoff (stable keys, input fingerprints, caps, in-review stops, uncertain receipts)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from tests.helpers import make_apng, make_rgba_png, run_cli


class GenerationHandoffTests(unittest.TestCase):
    def test_idempotent_key_fingerprint_budget_in_review_and_uncertain_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            base = make_rgba_png(root / "base.png", size=(32, 32), fill=(20, 30, 40, 255))
            gen_out_1 = make_rgba_png(
                root / "gen1.png",
                size=(32, 32),
                fill=(20, 30, 40, 255),
                patches=[((2, 2, 10, 10), (240, 190, 40, 255))],
            )
            gen_out_other = make_rgba_png(
                root / "gen_other.png",
                size=(32, 32),
                fill=(20, 30, 40, 255),
                patches=[((2, 2, 10, 10), (90, 210, 140, 255))],
            )

            proc, _ = run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "gen-t1",
                "--goal", "Generate handle update",
                "--baseline", str(base), "--edit-rect", "2,2,8,8",
                "--requirement", "Warm brass handle highlight",
                "--max-reworks", "2", "--max-generations", "2", "--json",
            )
            self.assertEqual(proc.returncode, 0)

            # 1. Request generation with stable key k1 -> consumes 1 of 2 budget.
            p1, d1 = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-t1",
                "--key", "k1", "--prompt", "Warm brass handle inside top-left",
                "--input-file", str(base), "--params-json", '{"seed": 42}', "--json",
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            assert d1 is not None
            self.assertFalse(d1["idempotent_replay"])
            self.assertTrue(d1["budget_charged"])
            self.assertEqual(d1["generations_used"], 1)
            self.assertEqual(d1["max_generations"], 2)

            # 2. Replay exact same key + exact same inputs -> idempotent, does NOT charge budget twice!
            p1_rep, d1_rep = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-t1",
                "--key", "k1", "--prompt", "Warm brass handle inside top-left",
                "--input-file", str(base), "--params-json", '{"seed": 42}', "--json",
            )
            self.assertEqual(p1_rep.returncode, 0)
            assert d1_rep is not None
            self.assertTrue(d1_rep["idempotent_replay"])
            self.assertFalse(d1_rep["budget_charged"])
            self.assertEqual(d1_rep["generations_used"], 1)
            self.assertEqual(d1_rep["input_fingerprint"], d1["input_fingerprint"])

            # 3. Same key with MODIFIED prompt -> REJECTED (input_fingerprint_mismatch).
            p_mut, d_mut = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-t1",
                "--key", "k1", "--prompt", "CHANGED PROMPT TEXT",
                "--input-file", str(base), "--params-json", '{"seed": 42}', "--json",
            )
            self.assertNotEqual(p_mut.returncode, 0)
            assert d_mut is not None
            self.assertEqual(d_mut["error_code"], "input_fingerprint_mismatch")

            # 4. Same key with MODIFIED input file content -> REJECTED.
            p_mut2, d_mut2 = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-t1",
                "--key", "k1", "--prompt", "Warm brass handle inside top-left",
                "--input-file", str(gen_out_other), "--params-json", '{"seed": 42}', "--json",
            )
            self.assertNotEqual(p_mut2.returncode, 0)
            assert d_mut2 is not None
            self.assertEqual(d_mut2["error_code"], "input_fingerprint_mismatch")

            # 5. Uncertain receipt -> transitions to awaiting_artifact ("等待原件") and BLOCKS new generation requests!
            p_unc, d_unc = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "gen-t1",
                "--key", "k1", "--status", "uncertain", "--note", "Export status unclear", "--json",
            )
            self.assertEqual(p_unc.returncode, 0)
            assert d_unc is not None
            self.assertEqual(d_unc["status"], "awaiting_artifact")
            self.assertTrue(d_unc["waiting_for_original"])

            p_blk, d_blk = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-t1",
                "--key", "k2", "--prompt", "Retry attempt", "--json",
            )
            self.assertNotEqual(p_blk.returncode, 0)
            assert d_blk is not None
            self.assertEqual(d_blk["error_code"], "awaiting_unresolved_receipt")

            # 6. Supply original artifact PNG -> verifies and moves k1 to received_verified.
            p_del, d_del = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "gen-t1",
                "--key", "k1", "--status", "delivered", "--artifact", str(gen_out_1), "--json",
            )
            self.assertEqual(p_del.returncode, 0)
            assert d_del is not None
            self.assertEqual(d_del["status"], "received_verified")

            # Replay exact same delivered artifact -> idempotent.
            p_del_rep, d_del_rep = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "gen-t1",
                "--key", "k1", "--status", "delivered", "--artifact", str(gen_out_1), "--json",
            )
            self.assertEqual(p_del_rep.returncode, 0)
            assert d_del_rep is not None
            self.assertTrue(d_del_rep["idempotent_replay"])

            # Conflicting artifact for already-verified key -> REJECTED.
            p_conf, d_conf = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "gen-t1",
                "--key", "k1", "--status", "delivered", "--artifact", str(gen_out_other), "--json",
            )
            self.assertNotEqual(p_conf.returncode, 0)
            assert d_conf is not None
            self.assertEqual(d_conf["error_code"], "receipt_conflict")

            # 7. Register candidate directly from verified generation key -> task is now IN REVIEW!
            p_reg, reg = run_cli(
                "candidate", "register", "--workspace", str(ws), "--task", "gen-t1",
                "--from-gen-key", "k1", "--json",
            )
            self.assertEqual(p_reg.returncode, 0)
            assert reg is not None
            self.assertEqual(reg["round_no"], 1)

            # While candidate is in review ("在审"), requesting a new generation MUST STOP!
            p_inrev, d_inrev = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-t1",
                "--key", "k2", "--prompt", "Another generation while still in review", "--json",
            )
            self.assertNotEqual(p_inrev.returncode, 0)
            assert d_inrev is not None
            self.assertEqual(d_inrev["error_code"], "task_in_review")

    def test_generation_authorization_cap_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "cap-gen",
                "--goal", "Budget cap check", "--requirement", "Clean silhouette",
                "--max-reworks", "2", "--max-generations", "1", "--json",
            )

            p1, d1 = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "cap-gen",
                "--key", "only-slot", "--prompt", "Attempt 1", "--json",
            )
            self.assertEqual(p1.returncode, 0)
            assert d1 is not None
            self.assertEqual(d1["generations_used"], 1)

            # Delivered without --artifact also enters awaiting_artifact!
            p_noart, d_noart = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "cap-gen",
                "--key", "only-slot", "--status", "delivered", "--json",
            )
            self.assertEqual(p_noart.returncode, 0)
            assert d_noart is not None
            self.assertEqual(d_noart["status"], "awaiting_artifact")

            # Mark failed cleanly, then try second key -> MUST STOP due to max_generations=1!
            p_fail, _ = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "cap-gen",
                "--key", "only-slot", "--status", "failed", "--note", "Cancelled externally", "--json",
            )
            self.assertEqual(p_fail.returncode, 0)

            p2, d2 = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "cap-gen",
                "--key", "second-slot", "--prompt", "Attempt 2 over budget", "--json",
            )
            self.assertNotEqual(p2.returncode, 0)
            assert d2 is not None
            self.assertEqual(d2["error_code"], "generation_limit_exceeded")

    def test_authorized_and_awaiting_block_new_keys_and_candidate_bypass_until_finalized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            base = make_rgba_png(root / "base.png", size=(32, 32), fill=(25, 35, 45, 255))
            direct_cand = make_rgba_png(
                root / "direct.png",
                size=(32, 32),
                fill=(25, 35, 45, 255),
                patches=[((2, 2, 10, 10), (200, 160, 40, 255))],
            )
            gen_out_2 = make_rgba_png(
                root / "gen2.png",
                size=(32, 32),
                fill=(25, 35, 45, 255),
                patches=[((2, 2, 10, 10), (80, 200, 120, 255))],
            )
            apng = make_apng(root / "anim.png", size=(32, 32))

            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "gen-gate",
                "--goal", "Prevent double-billing and receipt bypass",
                "--baseline", str(base), "--edit-rect", "2,2,8,8",
                "--requirement", "Clean top-left accent",
                "--max-reworks", "2", "--max-generations", "3", "--json",
            )

            # Invalid --params-json null / list rejected cleanly.
            for bad_params in ("null", "[1, 2]"):
                p_bp, d_bp = run_cli(
                    "gen", "request", "--workspace", str(ws), "--task", "gen-gate",
                    "--key", "bad-p", "--prompt", "Test", "--params-json", bad_params, "--json",
                )
                self.assertNotEqual(p_bp.returncode, 0)
                assert d_bp is not None
                self.assertEqual(d_bp["error_code"], "invalid_params")

            # 1. Authorize k1 -> status='authorized', budget 1/3.
            p1, d1 = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-gate",
                "--key", "k1", "--prompt", "Attempt 1", "--input-file", str(base), "--json",
            )
            self.assertEqual(p1.returncode, 0)
            assert d1 is not None
            self.assertEqual(d1["status"], "authorized")
            self.assertEqual(d1["generations_used"], 1)

            # 2. Same task + same key + same input -> idempotent replay (NO double charge!).
            p1_rep, d1_rep = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-gate",
                "--key", "k1", "--prompt", "Attempt 1", "--input-file", str(base), "--json",
            )
            self.assertEqual(p1_rep.returncode, 0)
            assert d1_rep is not None
            self.assertTrue(d1_rep["idempotent_replay"])
            self.assertFalse(d1_rep["budget_charged"])
            self.assertEqual(d1_rep["generations_used"], 1)

            # 3. NEW key k2 while k1 is still 'authorized' -> BLOCKED (cannot occupy second slot!).
            p_k2_blk, d_k2_blk = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-gate",
                "--key", "k2", "--prompt", "Attempt 2 while k1 open", "--json",
            )
            self.assertNotEqual(p_k2_blk.returncode, 0)
            assert d_k2_blk is not None
            self.assertEqual(d_k2_blk["error_code"], "pending_generation_authorized")

            # 4. Direct candidate register --image while k1 is 'authorized' -> BLOCKED (no receipt bypass!).
            p_byp1, d_byp1 = run_cli(
                "candidate", "register", "--workspace", str(ws), "--task", "gen-gate",
                "--image", str(direct_cand), "--json",
            )
            self.assertNotEqual(p_byp1.returncode, 0)
            assert d_byp1 is not None
            self.assertEqual(d_byp1["error_code"], "open_generation_receipt_pending")

            # `next` guides user to record the generation receipt first.
            p_nxt, d_nxt = run_cli("next", "--workspace", str(ws), "--task", "gen-gate", "--json")
            self.assertEqual(p_nxt.returncode, 0)
            assert d_nxt is not None
            self.assertEqual(d_nxt["next_step"]["action"], "record_generation_receipt")

            # 5. Move k1 to 'awaiting_artifact' -> same key still idempotent, new key & candidate bypass STILL blocked!
            run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "gen-gate",
                "--key", "k1", "--status", "uncertain", "--note", "Pending", "--json",
            )
            p1_rep2, d1_rep2 = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-gate",
                "--key", "k1", "--prompt", "Attempt 1", "--input-file", str(base), "--json",
            )
            self.assertEqual(p1_rep2.returncode, 0)
            assert d1_rep2 is not None
            self.assertTrue(d1_rep2["idempotent_replay"])
            self.assertEqual(d1_rep2["status"], "awaiting_artifact")

            p_byp2, d_byp2 = run_cli(
                "candidate", "register", "--workspace", str(ws), "--task", "gen-gate",
                "--image", str(direct_cand), "--json",
            )
            self.assertNotEqual(p_byp2.returncode, 0)
            assert d_byp2 is not None
            self.assertEqual(d_byp2["error_code"], "open_generation_receipt_pending")

            # Delivered receipt with APNG is rejected.
            p_apng, d_apng = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "gen-gate",
                "--key", "k1", "--status", "delivered", "--artifact", str(apng), "--json",
            )
            self.assertNotEqual(p_apng.returncode, 0)
            assert d_apng is not None
            self.assertEqual(d_apng["error_code"], "animated_png_unsupported")

            # 6. Finalize k1 as 'failed' -> NOW new key k2 is allowed (budget 2/3)!
            p_fail, _ = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "gen-gate",
                "--key", "k1", "--status", "failed", "--note", "External job failed", "--json",
            )
            self.assertEqual(p_fail.returncode, 0)

            p_k2, d_k2 = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-gate",
                "--key", "k2", "--prompt", "Attempt 2 after k1 failed", "--json",
            )
            self.assertEqual(p_k2.returncode, 0)
            assert d_k2 is not None
            self.assertEqual(d_k2["generations_used"], 2)
            self.assertTrue(d_k2["budget_charged"])

            # Verify k3 and direct candidate register are blocked again while k2 is authorized.
            p_k3_blk, d_k3_blk = run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "gen-gate",
                "--key", "k3", "--prompt", "Attempt 3 while k2 open", "--json",
            )
            self.assertNotEqual(p_k3_blk.returncode, 0)
            assert d_k3_blk is not None
            self.assertEqual(d_k3_blk["error_code"], "pending_generation_authorized")

            # 7. Finalize k2 as 'received_verified' -> NOW candidate register --from-gen-key k2 succeeds!
            p_del2, d_del2 = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "gen-gate",
                "--key", "k2", "--status", "delivered", "--artifact", str(gen_out_2), "--json",
            )
            self.assertEqual(p_del2.returncode, 0)
            assert d_del2 is not None
            self.assertEqual(d_del2["status"], "received_verified")

            p_reg2, d_reg2 = run_cli(
                "candidate", "register", "--workspace", str(ws), "--task", "gen-gate",
                "--from-gen-key", "k2", "--json",
            )
            self.assertEqual(p_reg2.returncode, 0)
            assert d_reg2 is not None
            self.assertEqual(d_reg2["round_no"], 1)

            # Budget list shows exactly 2 slots used (never double-charged).
            p_list, d_list = run_cli("gen", "list", "--workspace", str(ws), "--task", "gen-gate", "--json")
            self.assertEqual(p_list.returncode, 0)
            assert d_list is not None
            self.assertEqual(d_list["generations_used"], 2)

    def test_receipt_external_ref_conflict_even_with_identical_bytes_and_exact_retry_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            img = make_rgba_png(root / "out.png", size=(16, 16), fill=(40, 80, 120, 255))

            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "extref-t",
                "--goal", "External ref receipt conflict test", "--requirement", "Clean fill",
                "--max-reworks", "2", "--max-generations", "3", "--json",
            )
            run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "extref-t",
                "--key", "k-ext", "--prompt", "Generate test", "--json",
            )

            # 1. Uncertain receipt with external-ref 'ext-u1' -> exact retry idempotent, changed external-ref rejected!
            p_u1, d_u1 = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "extref-t",
                "--key", "k-ext", "--status", "uncertain", "--external-ref", "ext-u1",
                "--note", "waiting", "--json",
            )
            self.assertEqual(p_u1.returncode, 0)
            assert d_u1 is not None
            self.assertFalse(d_u1["idempotent_replay"])

            p_u1_rep, d_u1_rep = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "extref-t",
                "--key", "k-ext", "--status", "uncertain", "--external-ref", "ext-u1",
                "--note", "waiting", "--json",
            )
            self.assertEqual(p_u1_rep.returncode, 0)
            assert d_u1_rep is not None
            self.assertTrue(d_u1_rep["idempotent_replay"])

            p_u_conf, d_u_conf = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "extref-t",
                "--key", "k-ext", "--status", "uncertain", "--external-ref", "ext-u2",
                "--note", "waiting", "--json",
            )
            self.assertNotEqual(p_u_conf.returncode, 0)
            assert d_u_conf is not None
            self.assertEqual(d_u_conf["error_code"], "receipt_conflict")

            # 2. Deliver artifact with matching external-ref 'ext-u1' -> succeeds.
            p_d1, d_d1 = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "extref-t",
                "--key", "k-ext", "--status", "delivered", "--artifact", str(img),
                "--external-ref", "ext-u1", "--note", "final", "--json",
            )
            self.assertEqual(p_d1.returncode, 0, p_d1.stderr)
            assert d_d1 is not None
            self.assertFalse(d_d1["idempotent_replay"])

            # 3. Exact identical retry (same bytes, same external-ref, same note) -> idempotent!
            p_d1_rep, d_d1_rep = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "extref-t",
                "--key", "k-ext", "--status", "delivered", "--artifact", str(img),
                "--external-ref", "ext-u1", "--note", "final", "--json",
            )
            self.assertEqual(p_d1_rep.returncode, 0)
            assert d_d1_rep is not None
            self.assertTrue(d_d1_rep["idempotent_replay"])

            # 4. Same image bytes with CHANGED --external-ref -> MUST REJECT with receipt_conflict!
            p_c1, d_c1 = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "extref-t",
                "--key", "k-ext", "--status", "delivered", "--artifact", str(img),
                "--external-ref", "ext-other", "--note", "final", "--json",
            )
            self.assertNotEqual(p_c1.returncode, 0)
            assert d_c1 is not None
            self.assertEqual(d_c1["error_code"], "receipt_conflict")

            # 5. Same image bytes with OMITTED (--external-ref "") -> MUST ALSO REJECT with receipt_conflict!
            p_c2, d_c2 = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "extref-t",
                "--key", "k-ext", "--status", "delivered", "--artifact", str(img),
                "--note", "final", "--json",
            )
            self.assertNotEqual(p_c2.returncode, 0)
            assert d_c2 is not None
            self.assertEqual(d_c2["error_code"], "receipt_conflict")


if __name__ == "__main__":
    unittest.main()
