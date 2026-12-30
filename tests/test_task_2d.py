"""Tests for 2D task creation, single active candidate, content versioning, RGBA protection, restoration, and rework caps."""

from __future__ import annotations

import json
import shlex
import shutil
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
from pathlib import Path
from typing import Any
from unittest import mock

from PIL import Image

from sfart.db import WorkspaceStore
from sfart.errors import IntegrityError, StateError, ValidationError
from sfart.fs import ExclusiveEmptyDirClaim
from sfart.handoff import record_generation_receipt, request_generation
from sfart.imaging import (
    EditRect,
    compare_protected_region,
    inspect_png,
    inspect_png_bytes,
    load_rgba_png,
    load_rgba_png_bytes,
    read_and_inspect_png,
    render_stripped_png_bytes,
    restore_outside_edit_rect,
    write_stripped_png,
)
from sfart.workflow import create_task, deliver_task, register_candidate
from tests.helpers import (
    RELEASE_ROOT,
    build_minimal_valid_glb,
    clean_subprocess_env,
    flip_png_chunk_crc_bit,
    make_16bit_png,
    make_animated_gif,
    make_apng,
    make_jpeg,
    make_png_decompression_bomb_bytes,
    make_rgba_png,
    read_png_chunk_types,
    run_cli,
)


def _fill_and_submit(
    ws: Path,
    packet_dir: Path,
    seat: str,
    verdict: str,
    evidence: list[str],
    summary: str,
) -> tuple[int, dict | None]:
    seat_dir = packet_dir / f"seat_{seat.lower()}"
    template = json.loads((seat_dir / "response_template.json").read_text(encoding="utf-8"))
    template["verdict"] = verdict
    template["evidence"] = evidence
    template["summary"] = summary
    report_path = seat_dir / "filled_report.json"
    report_path.write_text(json.dumps(template, indent=2), encoding="utf-8")
    proc, data = run_cli(
        "review", "submit", "--workspace", str(ws), "--report", str(report_path), "--json"
    )
    return proc.returncode, data


class Task2DWorkflowTests(unittest.TestCase):
    def test_task_creation_validation_counterexamples(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            base = make_rgba_png(root / "base.png", size=(32, 32))

            # Missing both --reference and --requirement.
            proc, data = run_cli(
                "task", "create", "--workspace", str(ws),
                "--goal", "Edit badge", "--max-reworks", "2", "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "missing_seat_b_grounding")

            # --edit-rect without --baseline.
            proc, data = run_cli(
                "task", "create", "--workspace", str(ws),
                "--goal", "Edit badge", "--max-reworks", "2",
                "--edit-rect", "0,0,8,8", "--requirement", "Clean border", "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "edit_rect_requires_baseline")

            # --edit-rect out of baseline bounds.
            proc, data = run_cli(
                "task", "create", "--workspace", str(ws),
                "--goal", "Edit badge", "--max-reworks", "2",
                "--baseline", str(base), "--edit-rect", "20,20,16,16",
                "--requirement", "Clean border", "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "edit_rect_out_of_bounds")

            # Negative --max-reworks.
            proc, data = run_cli(
                "task", "create", "--workspace", str(ws),
                "--goal", "Edit badge", "--max-reworks", "-1",
                "--requirement", "Clean border", "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "invalid_max_reworks")

    def test_dimension_mismatch_and_single_active_candidate_and_content_versioning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            base = make_rgba_png(root / "base.png", size=(32, 32))
            wrong_size = make_rgba_png(root / "wrong.png", size=(32, 24))
            cand1 = make_rgba_png(
                root / "cand1.png",
                size=(32, 32),
                patches=[((4, 4, 12, 12), (240, 200, 40, 255))],
            )
            cand2 = make_rgba_png(
                root / "cand2.png",
                size=(32, 32),
                patches=[((4, 4, 12, 12), (40, 220, 120, 255))],
            )

            proc, _ = run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "t1",
                "--goal", "Repaint icon center", "--baseline", str(base),
                "--edit-rect", "4,4,8,8", "--requirement", "Bright center icon",
                "--max-reworks", "2", "--json",
            )
            self.assertEqual(proc.returncode, 0)

            # Wrong size rejected immediately.
            proc, data = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "t1", "--image", str(wrong_size), "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "dimension_mismatch")

            # Register valid round 1 candidate.
            proc, data = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "t1", "--image", str(cand1), "--json",
            )
            self.assertEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["round_no"], 1)

            # Second candidate while first is still active is rejected.
            proc, data = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "t1", "--image", str(cand2), "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "active_candidate_exists")

            # Reject round 1 via dual review.
            pkts = root / "pkts1"
            proc, _ = run_cli(
                "review", "export", "--workspace", str(ws),
                "--task", "t1", "--out", str(pkts), "--json",
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(
                _fill_and_submit(ws, pkts, "A", "reject", ["Center square color looks too harsh against slate."], "Needs softer tone")[0],
                0,
            )
            self.assertEqual(
                _fill_and_submit(ws, pkts, "B", "reject", ["Yellow swatch misses requirement tone."], "Reject round 1")[0],
                0,
            )
            proc, adj = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "t1", "--json")
            self.assertEqual(proc.returncode, 0)
            assert adj is not None
            self.assertEqual(adj["adjudication"]["outcome"], "rejected")

            # Trying to re-register the EXACT SAME pixels under a brand-new filename + different PNG metadata is REJECTED!
            renamed_same_pixels = make_rgba_png(
                root / "totally_new_name_v2.png",
                size=(32, 32),
                patches=[((4, 4, 12, 12), (240, 200, 40, 255))],
                metadata={"Comment": "pretend this is a new file"},
            )
            proc, data = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "t1", "--image", str(renamed_same_pixels), "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "duplicate_candidate_content")

            # Genuinely revised pixel content starts round 2.
            proc, data = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "t1", "--image", str(cand2), "--json",
            )
            self.assertEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["round_no"], 2)

    def test_alpha_only_protected_violation_blocks_signoff_and_restore_preserves_rgba(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            base = make_rgba_png(
                root / "base.png",
                size=(32, 32),
                fill=(40, 50, 70, 255),
                patches=[((20, 20, 26, 26), (180, 30, 30, 200))],
            )
            # Candidate edits inside edit_rect (2,2,10,10) with semi-transparent RGBA (100,200,255,128)
            # AND changes ONLY the alpha channel by 1 at pixel (22, 22) outside edit_rect!
            cand_alpha_leak = make_rgba_png(
                root / "cand_alpha_leak.png",
                size=(32, 32),
                fill=(40, 50, 70, 255),
                patches=[
                    ((2, 2, 12, 12), (100, 200, 255, 128)),
                    ((20, 20, 26, 26), (180, 30, 30, 200)),
                    ((22, 22, 23, 23), (180, 30, 30, 199)),  # 1-pixel alpha-only leak!
                ],
                metadata={"Author": "secret-artist", "Prompt": "internal prompt text"},
            )

            proc, _ = run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "alpha-test",
                "--goal", "Update semi-transparent top-left glyph",
                "--baseline", str(base), "--edit-rect", "2,2,10,10",
                "--reference", str(base), "--requirement", "Preserve lower-right seal untouched",
                "--max-reworks", "2", "--json",
            )
            self.assertEqual(proc.returncode, 0)

            proc, reg = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "alpha-test", "--image", str(cand_alpha_leak), "--json",
            )
            self.assertEqual(proc.returncode, 0)
            assert reg is not None
            self.assertEqual(reg["protected_region"]["protected_changed_pixels"], 1)
            self.assertEqual(reg["protected_region"]["max_outside_delta"], 1)
            self.assertFalse(reg["protected_region"]["passed"])

            # Even if BOTH reviewers approve with substantive evidence, adjudication MUST reject because outside diff > 0!
            pkts1 = root / "pkts1"
            run_cli("review", "export", "--workspace", str(ws), "--task", "alpha-test", "--out", str(pkts1), "--json")
            self.assertEqual(
                _fill_and_submit(ws, pkts1, "A", "approve", ["Top-left translucent glyph looks crisp and balanced."], "Looks clean")[0],
                0,
            )
            self.assertEqual(
                _fill_and_submit(ws, pkts1, "B", "approve", ["Top-left glyph matches requirement and seal looks intact to eye."], "Looks ok")[0],
                0,
            )
            proc, adj = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "alpha-test", "--json")
            self.assertEqual(proc.returncode, 0)
            assert adj is not None
            self.assertEqual(adj["adjudication"]["outcome"], "rejected")
            self.assertIn("protected_region_violation", adj["adjudication"]["reasons"])

            # Sign-off MUST fail.
            proc, sdata = run_cli(
                "signoff", "--workspace", str(ws), "--task", "alpha-test",
                "--signer", "author", "--confirm", "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            assert sdata is not None
            self.assertEqual(sdata["error_code"], "not_approved_for_signoff")

            # Restore protected region from baseline and verify exact 4-channel RGBA inside & outside edit_rect!
            restored = root / "restored.png"
            proc, rdata = run_cli(
                "restore", "--workspace", str(ws), "--task", "alpha-test",
                "--output", str(restored), "--json",
            )
            self.assertEqual(proc.returncode, 0)
            assert rdata is not None
            self.assertEqual(rdata["before_protected_changed_pixels"], 1)
            self.assertEqual(rdata["after_protected_changed_pixels"], 0)

            restored_img = load_rgba_png(restored)
            # Inside edit_rect: semi-transparent RGBA preserved verbatim (NOT alpha-blended onto baseline!).
            self.assertEqual(restored_img.getpixel((5, 5)), (100, 200, 255, 128))
            # Outside edit_rect: leaked pixel restored to exact baseline alpha 200.
            self.assertEqual(restored_img.getpixel((22, 22)), (180, 30, 30, 200))

            rep, _ = compare_protected_region(base, restored, EditRect(2, 2, 10, 10))
            self.assertTrue(rep.passed)

            # Register restored PNG as round 2, re-review, sign off, and deliver cleanly.
            proc, reg2 = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "alpha-test", "--image", str(restored), "--json",
            )
            self.assertEqual(proc.returncode, 0)
            assert reg2 is not None
            self.assertEqual(reg2["round_no"], 2)
            self.assertTrue(reg2["protected_region"]["passed"])

            pkts2 = root / "pkts2"
            run_cli("review", "export", "--workspace", str(ws), "--task", "alpha-test", "--out", str(pkts2), "--json")
            self.assertEqual(
                _fill_and_submit(ws, pkts2, "A", "approve", ["Top-left semi-transparent glyph is crisp and clean."], "Approved")[0],
                0,
            )
            self.assertEqual(
                _fill_and_submit(ws, pkts2, "B", "approve", ["Matches neutral requirement and reference seal cleanly."], "Approved")[0],
                0,
            )
            proc, adj2 = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "alpha-test", "--json")
            self.assertEqual(proc.returncode, 0)
            assert adj2 is not None
            self.assertEqual(adj2["adjudication"]["outcome"], "approved_for_signoff")

            proc, _ = run_cli(
                "signoff", "--workspace", str(ws), "--task", "alpha-test",
                "--signer", "author", "--confirm", "--json",
            )
            self.assertEqual(proc.returncode, 0)

            delivery_dir = root / "delivery"
            proc, ddata = run_cli(
                "deliver", "--workspace", str(ws), "--task", "alpha-test",
                "--out", str(delivery_dir), "--json",
            )
            self.assertEqual(proc.returncode, 0)
            assert ddata is not None
            self.assertEqual(sorted(p.name for p in delivery_dir.iterdir()), ["final_asset.png", "manifest.json"])
            self.assertLessEqual(set(read_png_chunk_types(delivery_dir / "final_asset.png")), {b"IHDR", b"IDAT", b"IEND"})
            self.assertEqual(
                inspect_png(delivery_dir / "final_asset.png").rgba_sha256,
                inspect_png(restored).rgba_sha256,
            )

    def test_rework_limit_enforced_strictly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            proc, _ = run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "cap-test",
                "--goal", "Simple icon", "--requirement", "Clean silhouette",
                "--max-reworks", "1", "--json",
            )
            self.assertEqual(proc.returncode, 0)

            # Round 1 (reworks_used = 0) -> reject.
            c1 = make_rgba_png(root / "c1.png", fill=(10, 10, 10, 255))
            c2 = make_rgba_png(root / "c2.png", fill=(20, 20, 20, 255))
            c3 = make_rgba_png(root / "c3.png", fill=(30, 30, 30, 255))

            for rnd, path in ((1, c1), (2, c2)):
                proc, _ = run_cli(
                    "candidate", "register", "--workspace", str(ws),
                    "--task", "cap-test", "--image", str(path), "--json",
                )
                self.assertEqual(proc.returncode, 0)
                pdir = root / f"pkts_{rnd}"
                run_cli("review", "export", "--workspace", str(ws), "--task", "cap-test", "--out", str(pdir), "--json")
                _fill_and_submit(ws, pdir, "A", "reject", ["Silhouette reads too dark at small scale."], "Reject")
                _fill_and_submit(ws, pdir, "B", "reject", ["Does not meet clean silhouette requirement."], "Reject")
                run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "cap-test", "--json")

            # Round 3 exceeds max_reworks=1 -> MUST BE REJECTED!
            proc, data = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "cap-test", "--image", str(c3), "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "rework_limit_exceeded")

    def test_pre_delivery_original_reverification_catches_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            base = make_rgba_png(root / "base.png", size=(32, 32))
            cand = make_rgba_png(
                root / "cand.png",
                size=(32, 32),
                patches=[((2, 2, 10, 10), (220, 180, 50, 255))],
            )

            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "tamper-dlv",
                "--goal", "Paint gold square", "--baseline", str(base),
                "--edit-rect", "2,2,8,8", "--requirement", "Gold square inside top-left",
                "--max-reworks", "1", "--json",
            )
            proc, reg = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "tamper-dlv", "--image", str(cand), "--json",
            )
            self.assertEqual(proc.returncode, 0)
            assert reg is not None
            cand_sha = reg["file_sha256"]

            pkts = root / "pkts"
            run_cli("review", "export", "--workspace", str(ws), "--task", "tamper-dlv", "--out", str(pkts), "--json")
            _fill_and_submit(ws, pkts, "A", "approve", ["Gold square edges are clean and readable."], "Approve")
            _fill_and_submit(ws, pkts, "B", "approve", ["Matches gold square requirement cleanly."], "Approve")
            run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "tamper-dlv", "--json")
            proc, _ = run_cli(
                "signoff", "--workspace", str(ws), "--task", "tamper-dlv",
                "--signer", "author", "--confirm", "--json",
            )
            self.assertEqual(proc.returncode, 0)

            # Corrupt the stored candidate blob on disk AFTER signoff, BEFORE deliver!
            blob_file = ws / "blobs" / cand_sha[:2] / f"{cand_sha}.png"
            backup = root / "blob_backup.png"
            shutil.copyfile(blob_file, backup)
            make_rgba_png(blob_file, size=(32, 32), fill=(255, 0, 0, 255))

            dlv_fail = root / "delivery_tampered"
            proc, data = run_cli(
                "deliver", "--workspace", str(ws), "--task", "tamper-dlv",
                "--out", str(dlv_fail), "--json",
            )
            self.assertNotEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "stored_blob_tampered")
            self.assertFalse(dlv_fail.exists())

            # Restore valid candidate blob, then tamper with BASELINE blob -> delivery MUST ALSO FAIL!
            shutil.copyfile(backup, blob_file)
            base_sha = inspect_png(base).file_sha256
            base_blob = ws / "blobs" / base_sha[:2] / f"{base_sha}.png"
            base_backup = root / "base_backup.png"
            shutil.copyfile(base_blob, base_backup)
            make_rgba_png(base_blob, size=(32, 32), fill=(0, 255, 0, 255))

            dlv_base_fail = root / "delivery_base_tampered"
            proc_b, data_b = run_cli(
                "deliver", "--workspace", str(ws), "--task", "tamper-dlv",
                "--out", str(dlv_base_fail), "--json",
            )
            self.assertNotEqual(proc_b.returncode, 0)
            assert data_b is not None
            self.assertEqual(data_b["error_code"], "stored_blob_tampered")
            self.assertFalse(dlv_base_fail.exists())

            # Restore valid baseline blob -> delivery now succeeds cleanly.
            shutil.copyfile(base_backup, base_blob)
            dlv_ok = root / "delivery_clean"
            proc, data = run_cli(
                "deliver", "--workspace", str(ws), "--task", "tamper-dlv",
                "--out", str(dlv_ok), "--json",
            )
            self.assertEqual(proc.returncode, 0)
            assert data is not None
            self.assertTrue((dlv_ok / "final_asset.png").is_file())

    def test_restore_refuses_overwrite_workspace_symlinks_and_non_png(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            base = make_rgba_png(root / "base.png", size=(32, 32), fill=(30, 40, 50, 255))
            cand = make_rgba_png(
                root / "cand.png",
                size=(32, 32),
                fill=(30, 40, 50, 255),
                patches=[
                    ((2, 2, 10, 10), (220, 170, 50, 255)),
                    ((20, 20, 24, 24), (255, 0, 0, 255)),  # outside edit_rect
                ],
            )
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "rst-guard",
                "--goal", "Restore path safety", "--baseline", str(base),
                "--edit-rect", "2,2,8,8", "--requirement", "Clean patch",
                "--max-reworks", "2", "--json",
            )
            proc, reg = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "rst-guard", "--image", str(cand), "--json",
            )
            self.assertEqual(proc.returncode, 0)
            assert reg is not None

            # 1. Removed --overwrite flag is rejected by CLI parser.
            p_ov, _ = run_cli(
                "restore", "--workspace", str(ws), "--task", "rst-guard",
                "--output", str(root / "new_a.png"), "--overwrite", "--json",
            )
            self.assertNotEqual(p_ov.returncode, 0)
            self.assertFalse((root / "new_a.png").exists())

            # 2. Cannot overwrite existing baseline or candidate PNG.
            base_bytes = base.read_bytes()
            p_base, d_base = run_cli(
                "restore", "--workspace", str(ws), "--task", "rst-guard",
                "--output", str(base), "--json",
            )
            self.assertNotEqual(p_base.returncode, 0)
            assert d_base is not None
            self.assertEqual(d_base["error_code"], "output_file_exists")
            self.assertEqual(base.read_bytes(), base_bytes)

            # 3. Cannot write to workspace DB, workspace blobs, or ANY new .png inside workspace.
            db_file = ws / "sfart.db"
            db_bytes = db_file.read_bytes()
            p_db, d_db = run_cli(
                "restore", "--workspace", str(ws), "--task", "rst-guard",
                "--output", str(db_file), "--json",
            )
            self.assertNotEqual(p_db.returncode, 0)
            assert d_db is not None
            self.assertEqual(db_file.read_bytes(), db_bytes)

            cand_sha = reg["file_sha256"]
            blob_file = ws / "blobs" / cand_sha[:2] / f"{cand_sha}.png"
            blob_bytes = blob_file.read_bytes()
            p_blob, d_blob = run_cli(
                "restore", "--workspace", str(ws), "--task", "rst-guard",
                "--output", str(blob_file), "--json",
            )
            self.assertNotEqual(p_blob.returncode, 0)
            assert d_blob is not None
            self.assertEqual(blob_file.read_bytes(), blob_bytes)

            inside_ws_png = ws / "sneaky_new.png"
            p_inws, d_inws = run_cli(
                "restore", "--workspace", str(ws), "--task", "rst-guard",
                "--output", str(inside_ws_png), "--json",
            )
            self.assertNotEqual(p_inws.returncode, 0)
            assert d_inws is not None
            self.assertEqual(d_inws["error_code"], "output_inside_workspace")
            self.assertFalse(inside_ws_png.exists())

            # 4. Cannot write through symlink to baseline, symlink to workspace dir, or dangling symlink!
            link_to_base = root / "link_base.png"
            link_to_base.symlink_to(base)
            p_sym1, d_sym1 = run_cli(
                "restore", "--workspace", str(ws), "--task", "rst-guard",
                "--output", str(link_to_base), "--json",
            )
            self.assertNotEqual(p_sym1.returncode, 0)
            assert d_sym1 is not None
            self.assertEqual(d_sym1["error_code"], "output_is_symlink")
            self.assertEqual(base.read_bytes(), base_bytes)

            dangling_link = root / "dangling.png"
            dangling_link.symlink_to(ws / "target_does_not_exist.png")
            p_sym2, d_sym2 = run_cli(
                "restore", "--workspace", str(ws), "--task", "rst-guard",
                "--output", str(dangling_link), "--json",
            )
            self.assertNotEqual(p_sym2.returncode, 0)
            assert d_sym2 is not None
            self.assertEqual(d_sym2["error_code"], "output_is_symlink")
            self.assertFalse((ws / "target_does_not_exist.png").exists())

            link_ws_dir = root / "link_ws"
            link_ws_dir.symlink_to(ws)
            p_sym3, d_sym3 = run_cli(
                "restore", "--workspace", str(ws), "--task", "rst-guard",
                "--output", str(link_ws_dir / "via_dir_link.png"), "--json",
            )
            self.assertNotEqual(p_sym3.returncode, 0)
            assert d_sym3 is not None
            self.assertEqual(d_sym3["error_code"], "output_inside_workspace")
            self.assertFalse((ws / "via_dir_link.png").exists())

            # 5. Non-.png extension rejected even if file doesn't exist yet.
            non_png = root / "restored.jpg"
            p_ext, d_ext = run_cli(
                "restore", "--workspace", str(ws), "--task", "rst-guard",
                "--output", str(non_png), "--json",
            )
            self.assertNotEqual(p_ext.returncode, 0)
            assert d_ext is not None
            self.assertEqual(d_ext["error_code"], "invalid_output_extension")
            self.assertFalse(non_png.exists())

            # 6. Fresh new .png outside workspace succeeds cleanly.
            good_out = root / "restored_fresh.png"
            p_ok, d_ok = run_cli(
                "restore", "--workspace", str(ws), "--task", "rst-guard",
                "--output", str(good_out), "--json",
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
            assert d_ok is not None
            self.assertEqual(d_ok["after_protected_changed_pixels"], 0)
            self.assertTrue(good_out.is_file())

    def test_animated_and_non_static_images_rejected_across_2d_inputs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            static_base = make_rgba_png(root / "base.png", size=(32, 32))
            apng = make_apng(root / "anim.png", size=(32, 32))
            gif = make_animated_gif(root / "anim.gif", size=(32, 32))
            jpg = make_jpeg(root / "photo.jpg", size=(32, 32))
            bomb = root / "bomb.png"
            bomb.write_bytes(make_png_decompression_bomb_bytes())

            # Task create rejects APNG baseline and APNG reference.
            p_apng_b, d_apng_b = run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "bad-b",
                "--goal", "Reject APNG", "--baseline", str(apng),
                "--requirement", "Static only", "--max-reworks", "1", "--json",
            )
            self.assertNotEqual(p_apng_b.returncode, 0)
            assert d_apng_b is not None
            self.assertEqual(d_apng_b["error_code"], "animated_png_unsupported")

            p_apng_r, d_apng_r = run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "bad-r",
                "--goal", "Reject APNG ref", "--reference", str(apng),
                "--max-reworks", "1", "--json",
            )
            self.assertNotEqual(p_apng_r.returncode, 0)
            assert d_apng_r is not None
            self.assertEqual(d_apng_r["error_code"], "animated_png_unsupported")

            # Valid static task creation.
            p_ok, _ = run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "static-only",
                "--goal", "Static PNG only", "--baseline", str(static_base),
                "--requirement", "Static only", "--max-reworks", "1", "--json",
            )
            self.assertEqual(p_ok.returncode, 0)

            # Candidate register rejects APNG, animated GIF, JPEG, and decompression bomb without traceback!
            for bad_path, expected_code in (
                (apng, "animated_png_unsupported"),
                (gif, "animated_image_unsupported"),
                (jpg, "unsupported_image_format"),
                (bomb, "image_decompression_bomb"),
            ):
                p_bad, d_bad = run_cli(
                    "candidate", "register", "--workspace", str(ws),
                    "--task", "static-only", "--image", str(bad_path), "--json",
                )
                self.assertNotEqual(p_bad.returncode, 0)
                self.assertNotIn("Traceback", p_bad.stderr)
                assert d_bad is not None
                self.assertEqual(d_bad["error_code"], expected_code)

    def test_16bit_png_rejected_across_all_imaging_and_cli_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            static_base = make_rgba_png(root / "base.png", size=(16, 16), fill=(30, 40, 50, 255))

            p16_gray = make_16bit_png(root / "gray16.png", color_type=0, size=(16, 16), sample_values=(0x8001,))
            p16_rgb = make_16bit_png(root / "rgb16.png", color_type=2, size=(16, 16), sample_values=(0x8001, 0x8002, 0x8003))
            p16_ga = make_16bit_png(root / "ga16.png", color_type=4, size=(16, 16), sample_values=(0x8001, 0xFFFF))
            p16_rgba = make_16bit_png(root / "rgba16.png", color_type=6, size=(16, 16), sample_values=(0x8001, 0x8002, 0x8003, 0xFFFF))

            # Direct imaging.py entry points reject ALL 16-bit PNGs before Pillow RGBA conversion.
            for p16 in (p16_gray, p16_rgb, p16_ga, p16_rgba):
                raw16 = p16.read_bytes()
                with self.assertRaises(ValidationError) as ctx_i:
                    inspect_png(p16)
                self.assertEqual(ctx_i.exception.code, "unsupported_png_bit_depth")

                with self.assertRaises(ValidationError) as ctx_ib:
                    inspect_png_bytes(raw16, label=p16.name)
                self.assertEqual(ctx_ib.exception.code, "unsupported_png_bit_depth")

                with self.assertRaises(ValidationError) as ctx_ri:
                    read_and_inspect_png(p16)
                self.assertEqual(ctx_ri.exception.code, "unsupported_png_bit_depth")

                with self.assertRaises(IntegrityError) as ctx_l:
                    load_rgba_png(p16)
                self.assertEqual(ctx_l.exception.code, "unsupported_png_bit_depth")

                with self.assertRaises(IntegrityError) as ctx_lb:
                    load_rgba_png_bytes(raw16, label=p16.name)
                self.assertEqual(ctx_lb.exception.code, "unsupported_png_bit_depth")

                with self.assertRaises(IntegrityError) as ctx_ws:
                    write_stripped_png(p16, root / f"stripped_{p16.name}")
                self.assertEqual(ctx_ws.exception.code, "unsupported_png_bit_depth")

                with self.assertRaises(IntegrityError) as ctx_cmp:
                    compare_protected_region(static_base, p16, EditRect(0, 0, 8, 8))
                self.assertEqual(ctx_cmp.exception.code, "unsupported_png_bit_depth")

                with self.assertRaises(IntegrityError) as ctx_rst:
                    restore_outside_edit_rect(static_base, p16, EditRect(0, 0, 8, 8), root / f"rst_{p16.name}")
                self.assertEqual(ctx_rst.exception.code, "unsupported_png_bit_depth")

            # CLI entry points reject 16-bit grayscale & RGB PNGs cleanly.
            for p16 in (p16_gray, p16_rgb, p16_rgba):
                p_tb, d_tb = run_cli(
                    "task", "create", "--workspace", str(ws), "--task-id", f"b-{p16.stem}",
                    "--goal", "Reject 16-bit baseline", "--baseline", str(p16),
                    "--requirement", "8-bit only", "--max-reworks", "1", "--json",
                )
                self.assertEqual(p_tb.returncode, 2)
                assert d_tb is not None
                self.assertEqual(d_tb["error_code"], "unsupported_png_bit_depth")

                p_tr, d_tr = run_cli(
                    "task", "create", "--workspace", str(ws), "--task-id", f"r-{p16.stem}",
                    "--goal", "Reject 16-bit ref", "--reference", str(p16),
                    "--max-reworks", "1", "--json",
                )
                self.assertEqual(p_tr.returncode, 2)
                assert d_tr is not None
                self.assertEqual(d_tr["error_code"], "unsupported_png_bit_depth")

            # Valid 8-bit grayscale, RGB, palette, and RGBA static PNGs still pass cleanly.
            gray8 = root / "gray8.png"
            Image.new("L", (16, 16), 120).save(gray8, format="PNG")
            rgb8 = root / "rgb8.png"
            Image.new("RGB", (16, 16), (40, 80, 120)).save(rgb8, format="PNG")
            pal8 = root / "pal8.png"
            Image.new("RGB", (16, 16), (20, 60, 100)).convert("P").save(pal8, format="PNG")
            for ok_img in (gray8, rgb8, pal8, static_base):
                d_ok = inspect_png(ok_img)
                self.assertEqual((d_ok.width, d_ok.height), (16, 16))

            # Candidate register & gen receipt also reject 16-bit PNGs.
            p_ok, _ = run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "ok-8bit",
                "--goal", "8-bit task", "--baseline", str(static_base),
                "--requirement", "8-bit only", "--max-reworks", "1", "--json",
            )
            self.assertEqual(p_ok.returncode, 0)

            for p16 in (p16_gray, p16_rgb):
                p_c, d_c = run_cli(
                    "candidate", "register", "--workspace", str(ws),
                    "--task", "ok-8bit", "--image", str(p16), "--json",
                )
                self.assertEqual(p_c.returncode, 2)
                assert d_c is not None
                self.assertEqual(d_c["error_code"], "unsupported_png_bit_depth")

            run_cli(
                "gen", "request", "--workspace", str(ws), "--task", "ok-8bit",
                "--key", "g16", "--prompt", "8-bit output", "--json",
            )
            p_gr, d_gr = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "ok-8bit",
                "--key", "g16", "--status", "delivered", "--artifact", str(p16_rgb), "--json",
            )
            self.assertEqual(p_gr.returncode, 2)
            assert d_gr is not None
            self.assertEqual(d_gr["error_code"], "unsupported_png_bit_depth")

    def test_empty_edit_rect_rejected_and_unprotected_manifest_uses_null_not_zero(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            base = make_rgba_png(root / "base.png", size=(16, 16), fill=(40, 50, 60, 255))
            cand = make_rgba_png(root / "cand.png", size=(16, 16), fill=(90, 120, 150, 255))

            # Explicit --edit-rect "" or whitespace MUST error (NOT silently treated as unconfigured!).
            for empty_val in ("", "   "):
                p_bad, d_bad = run_cli(
                    "task", "create", "--workspace", str(ws), "--task-id", "bad-rect",
                    "--goal", "Reject empty edit-rect",
                    "--baseline", str(base), "--edit-rect", empty_val,
                    "--requirement", "Must fail", "--max-reworks", "1", "--json",
                )
                self.assertEqual(p_bad.returncode, 2)
                assert d_bad is not None
                self.assertEqual(d_bad["error_code"], "invalid_edit_rect")

            # Unprotected task (no baseline, no edit_rect): manifest must report checked=false & null, NOT 0 pixels!
            p_cr, _ = run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "unprot-1",
                "--goal", "Unprotected delivery manifest test",
                "--requirement", "Clean silhouette", "--max-reworks", "1", "--json",
            )
            self.assertEqual(p_cr.returncode, 0)
            p_rg, _ = run_cli(
                "candidate", "register", "--workspace", str(ws), "--task", "unprot-1",
                "--image", str(cand), "--json",
            )
            self.assertEqual(p_rg.returncode, 0)
            pkts = root / "pkts"
            run_cli("review", "export", "--workspace", str(ws), "--task", "unprot-1", "--out", str(pkts), "--json")
            self.assertEqual(_fill_and_submit(ws, pkts, "A", "approve", ["Silhouette reads clearly with balanced tone."], "OK A")[0], 0)
            self.assertEqual(_fill_and_submit(ws, pkts, "B", "approve", ["Matches clean silhouette requirement cleanly."], "OK B")[0], 0)
            self.assertEqual(run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "unprot-1", "--json")[0].returncode, 0)
            self.assertEqual(
                run_cli("signoff", "--workspace", str(ws), "--task", "unprot-1", "--signer", "author", "--confirm", "--json")[0].returncode,
                0,
            )
            dlv = root / "delivery"
            p_dlv, _ = run_cli("deliver", "--workspace", str(ws), "--task", "unprot-1", "--out", str(dlv), "--json")
            self.assertEqual(p_dlv.returncode, 0)

            manifest = json.loads((dlv / "manifest.json").read_text(encoding="utf-8"))
            prc = manifest["protected_region_check"]
            self.assertIs(prc["checked"], False)
            self.assertEqual(prc["status"], "not_checked")
            self.assertIsNone(prc["edit_rect"])
            self.assertIsNone(prc["outside_changed_pixels"])

    def test_verified_bytes_ingest_and_midflight_change_rollback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            store = WorkspaceStore(ws)
            store.ensure_initialized()

            img1 = make_rgba_png(root / "img1.png", size=(16, 16), fill=(10, 20, 30, 255))
            img2 = make_rgba_png(root / "img2.png", size=(16, 16), fill=(210, 220, 230, 255))

            # 1. If source mutates between inspect_png and store_verified_blob(..., expected_sha256=...), MUST fail & roll back!
            dig1 = inspect_png(img1)
            img1.write_bytes(img2.read_bytes())
            with self.assertRaises(IntegrityError) as ctx_mut:
                store.store_verified_blob(img1, "png", expected_sha256=dig1.file_sha256)
            self.assertEqual(ctx_mut.exception.code, "source_file_changed")

            # Restore img1 to distinct content for ingestion tests.
            img1 = make_rgba_png(root / "img1_clean.png", size=(16, 16), fill=(10, 20, 30, 255))
            ref1 = make_rgba_png(root / "ref1_clean.png", size=(16, 16), fill=(50, 60, 70, 255))

            # 2. Simulate digest mismatch returned by storage during create_task / register_candidate / gen receipt -> rollback!
            with mock.patch.object(
                store, "store_verified_bytes", return_value=("blobs/00/" + "0" * 64 + ".png", "0" * 64)
            ):
                with self.assertRaises(IntegrityError) as ctx_ct:
                    create_task(
                        store,
                        task_id="rollback-t",
                        goal="Rollback test",
                        max_reworks=1,
                        baseline_path=img1,
                        reference_paths=[ref1],
                    )
                self.assertEqual(ctx_ct.exception.code, "source_file_changed")

            # Verify DB rolled back cleanly: task was NOT created!
            with store.readonly() as conn:
                self.assertIsNone(conn.execute("SELECT 1 FROM tasks WHERE task_id = 'rollback-t'").fetchone())

            # Create task cleanly, then verify candidate & generation receipt rollback on mid-flight digest mismatch.
            create_task(
                store,
                task_id="atomic-t",
                goal="Atomic verified bytes",
                max_reworks=1,
                baseline_path=img1,
                reference_paths=[ref1],
            )
            with mock.patch.object(
                store, "store_verified_bytes", return_value=("blobs/00/" + "0" * 64 + ".png", "0" * 64)
            ):
                with self.assertRaises(IntegrityError) as ctx_rc:
                    register_candidate(store, task_id="atomic-t", image_path=img2)
                self.assertEqual(ctx_rc.exception.code, "source_file_changed")

            with store.readonly() as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM candidates WHERE task_id = 'atomic-t'").fetchone()[0],
                    0,
                )

            request_generation(store, task_id="atomic-t", idempotency_key="gk1", prompt="Gen")
            with mock.patch.object(
                store, "store_verified_bytes", return_value=("blobs/00/" + "0" * 64 + ".png", "0" * 64)
            ):
                with self.assertRaises(IntegrityError) as ctx_gr:
                    record_generation_receipt(
                        store,
                        task_id="atomic-t",
                        idempotency_key="gk1",
                        receipt_status="delivered",
                        artifact_path=img2,
                    )
                self.assertEqual(ctx_gr.exception.code, "source_file_changed")

            with store.readonly() as conn:
                row = conn.execute(
                    "SELECT status FROM generation_requests WHERE task_id = 'atomic-t' AND idempotency_key = 'gk1'"
                ).fetchone()
                self.assertEqual(row["status"], "authorized")

    def test_seat_b_reference_missing_and_tampered_blocked_before_signoff_delivery_and_3d(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            base = make_rgba_png(root / "base.png", size=(32, 32), fill=(20, 30, 40, 255))
            ref1 = make_rgba_png(root / "ref1.png", size=(32, 32), fill=(60, 70, 80, 255))
            ref2 = make_rgba_png(root / "ref2.png", size=(32, 32), fill=(110, 120, 130, 255))
            cand = make_rgba_png(
                root / "cand.png",
                size=(32, 32),
                fill=(20, 30, 40, 255),
                patches=[((2, 2, 10, 10), (220, 180, 50, 255))],
            )

            p_cr, _ = run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "ref-guard",
                "--goal", "Verify Seat B references before signoff/delivery/3D",
                "--baseline", str(base), "--edit-rect", "2,2,8,8",
                "--reference", str(ref1), "--reference", str(ref2),
                "--max-reworks", "1", "--json",
            )
            self.assertEqual(p_cr.returncode, 0)
            self.assertEqual(
                run_cli("candidate", "register", "--workspace", str(ws), "--task", "ref-guard", "--image", str(cand), "--json")[0].returncode,
                0,
            )
            pkts = root / "pkts"
            run_cli("review", "export", "--workspace", str(ws), "--task", "ref-guard", "--out", str(pkts), "--json")
            self.assertEqual(_fill_and_submit(ws, pkts, "A", "approve", ["Top-left warm square reads crisply on slate."], "OK A")[0], 0)
            self.assertEqual(_fill_and_submit(ws, pkts, "B", "approve", ["Matches both references with protected region clean."], "OK B")[0], 0)
            self.assertEqual(run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "ref-guard", "--json")[0].returncode, 0)

            # Locate reference #2 blob in workspace.
            conn = sqlite3.connect(str(ws / "sfart.db"))
            conn.row_factory = sqlite3.Row
            refs = json.loads(conn.execute("SELECT references_json FROM tasks WHERE task_id = 'ref-guard'").fetchone()["references_json"])
            conn.close()
            self.assertEqual(len(refs), 2)
            ref2_blob = ws / refs[1]["relpath"]
            orig_ref2_bytes = ref2_blob.read_bytes()

            # 1. Missing Seat B reference #2 BEFORE signoff -> MUST FAIL!
            ref2_blob.unlink()
            p_s1, d_s1 = run_cli("signoff", "--workspace", str(ws), "--task", "ref-guard", "--signer", "author", "--confirm", "--json")
            self.assertNotEqual(p_s1.returncode, 0)
            assert d_s1 is not None
            self.assertEqual(d_s1["error_code"], "stored_blob_missing")

            # 2. Tampered Seat B reference #2 BEFORE signoff -> MUST FAIL!
            make_rgba_png(ref2_blob, size=(32, 32), fill=(255, 0, 0, 255))
            p_s2, d_s2 = run_cli("signoff", "--workspace", str(ws), "--task", "ref-guard", "--signer", "author", "--confirm", "--json")
            self.assertNotEqual(p_s2.returncode, 0)
            assert d_s2 is not None
            self.assertEqual(d_s2["error_code"], "stored_blob_tampered")

            # Restore reference #2 -> signoff succeeds!
            ref2_blob.write_bytes(orig_ref2_bytes)
            p_sok, _ = run_cli("signoff", "--workspace", str(ws), "--task", "ref-guard", "--signer", "author", "--confirm", "--json")
            self.assertEqual(p_sok.returncode, 0)

            # 3. Missing & tampered Seat B reference #2 BEFORE delivery -> MUST FAIL!
            ref2_blob.unlink()
            p_d1, d_d1 = run_cli("deliver", "--workspace", str(ws), "--task", "ref-guard", "--out", str(root / "dlv_fail1"), "--json")
            self.assertNotEqual(p_d1.returncode, 0)
            assert d_d1 is not None
            self.assertEqual(d_d1["error_code"], "stored_blob_missing")

            make_rgba_png(ref2_blob, size=(32, 32), fill=(0, 255, 0, 255))
            p_d2, d_d2 = run_cli("deliver", "--workspace", str(ws), "--task", "ref-guard", "--out", str(root / "dlv_fail2"), "--json")
            self.assertNotEqual(p_d2.returncode, 0)
            assert d_d2 is not None
            self.assertEqual(d_d2["error_code"], "stored_blob_tampered")

            # Tamper reference #2 RGBA digest in DB while keeping valid file -> reference_rgba_tampered!
            ref2_blob.write_bytes(orig_ref2_bytes)
            bad_refs = [dict(r) for r in refs]
            bad_refs[1]["rgba_sha256"] = "f" * 64
            conn = sqlite3.connect(str(ws / "sfart.db"))
            conn.execute("UPDATE tasks SET references_json = ? WHERE task_id = 'ref-guard'", (json.dumps(bad_refs),))
            conn.commit()
            conn.close()
            p_d3, d_d3 = run_cli("deliver", "--workspace", str(ws), "--task", "ref-guard", "--out", str(root / "dlv_fail3"), "--json")
            self.assertNotEqual(p_d3.returncode, 0)
            assert d_d3 is not None
            self.assertEqual(d_d3["error_code"], "reference_rgba_tampered")

            # Restore references_json -> delivery succeeds!
            conn = sqlite3.connect(str(ws / "sfart.db"))
            conn.execute("UPDATE tasks SET references_json = ? WHERE task_id = 'ref-guard'", (json.dumps(refs),))
            conn.commit()
            conn.close()
            p_dok, _ = run_cli("deliver", "--workspace", str(ws), "--task", "ref-guard", "--out", str(root / "dlv_ok"), "--json")
            self.assertEqual(p_dok.returncode, 0)

            # 4. Tampered Seat B reference #2 BEFORE 3D model register -> MUST FAIL via reverify_approved_2d_concept!
            glb = build_minimal_valid_glb(root / "mesh.glb")
            make_rgba_png(ref2_blob, size=(32, 32), fill=(0, 0, 255, 255))
            p_m1, d_m1 = run_cli(
                "model", "register", "--workspace", str(ws), "--task", "ref-guard",
                "--glb", str(glb), "--model-id", "mdl-rg", "--json",
            )
            self.assertNotEqual(p_m1.returncode, 0)
            assert d_m1 is not None
            self.assertEqual(d_m1["error_code"], "stored_blob_tampered")

            # Restore reference #2 -> 3D model register succeeds!
            ref2_blob.write_bytes(orig_ref2_bytes)
            p_m2, _ = run_cli(
                "model", "register", "--workspace", str(ws), "--task", "ref-guard",
                "--glb", str(glb), "--model-id", "mdl-rg", "--json",
            )
            self.assertEqual(p_m2.returncode, 0)

    def test_next_command_quotes_workspace_with_spaces_and_is_executable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "my art workspace with spaces"
            cand = make_rgba_png(root / "cand.png", size=(16, 16), fill=(40, 80, 120, 255))

            p_cr, _ = run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "sp-task",
                "--goal", "Workspace quoting check", "--requirement", "Clean fill",
                "--max-reworks", "1", "--json",
            )
            self.assertEqual(p_cr.returncode, 0)

            # State: created -> next command contains properly quoted --workspace.
            p_n1, d_n1 = run_cli("next", "--workspace", str(ws), "--task", "sp-task", "--json")
            self.assertEqual(p_n1.returncode, 0)
            assert d_n1 is not None
            cmd1 = d_n1["next_step"]["command"]
            tokens1 = shlex.split(cmd1)
            self.assertEqual(tokens1[0], "sfart")
            self.assertIn("--workspace", tokens1)
            self.assertEqual(tokens1[tokens1.index("--workspace") + 1], str(ws))

            # Advance to both seats submitted so `next` outputs directly executable `review adjudicate` command!
            run_cli("candidate", "register", "--workspace", str(ws), "--task", "sp-task", "--image", str(cand), "--json")
            pkts = root / "pkts space dir"
            run_cli("review", "export", "--workspace", str(ws), "--task", "sp-task", "--out", str(pkts), "--json")
            self.assertEqual(_fill_and_submit(ws, pkts, "A", "approve", ["Clean tone across full canvas frame."], "OK A")[0], 0)
            self.assertEqual(_fill_and_submit(ws, pkts, "B", "approve", ["Matches clean fill requirement accurately."], "OK B")[0], 0)

            p_n2, d_n2 = run_cli("next", "--workspace", str(ws), "--task", "sp-task", "--json")
            self.assertEqual(p_n2.returncode, 0)
            assert d_n2 is not None
            self.assertEqual(d_n2["next_step"]["action"], "adjudicate")
            cmd2 = d_n2["next_step"]["command"]
            tokens2 = shlex.split(cmd2)
            self.assertEqual(tokens2[0], "sfart")
            self.assertEqual(tokens2[tokens2.index("--workspace") + 1], str(ws))

            # Actually execute the parsed command emitted by `next`!
            p_exec, d_exec = run_cli(*tokens2[1:], "--json")
            self.assertEqual(p_exec.returncode, 0, p_exec.stderr)
            assert d_exec is not None
            self.assertEqual(d_exec["adjudication"]["outcome"], "approved_for_signoff")

    def test_signoff_requires_confirm_and_green_channel_single_pixel_violation_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            base = make_rgba_png(root / "base.png", size=(32, 32), fill=(40, 50, 70, 255))
            # Edit inside edit_rect (2,2,8,8) AND modify ONLY the GREEN channel by +1 at (20, 20) outside edit_rect!
            cand_green_leak = make_rgba_png(
                root / "cand_green_leak.png",
                size=(32, 32),
                fill=(40, 50, 70, 255),
                patches=[
                    ((2, 2, 10, 10), (210, 175, 60, 255)),
                    ((20, 20, 21, 21), (40, 51, 70, 255)),  # 1-pixel green-channel-only change (+1 G)!
                ],
            )
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "green-confirm",
                "--goal", "Verify green-channel 1px rejection and explicit --confirm signoff",
                "--baseline", str(base), "--edit-rect", "2,2,8,8",
                "--requirement", "Gold patch inside top-left, protected area untouched",
                "--max-reworks", "2", "--json",
            )
            p_reg, d_reg = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "green-confirm", "--image", str(cand_green_leak), "--json",
            )
            self.assertEqual(p_reg.returncode, 0)
            assert d_reg is not None
            self.assertEqual(d_reg["protected_region"]["protected_changed_pixels"], 1)
            self.assertEqual(d_reg["protected_region"]["max_outside_delta"], 1)
            self.assertFalse(d_reg["protected_region"]["passed"])

            # Even if both seats approve with evidence, adjudication MUST reject the green-channel 1px violation!
            pkts1 = root / "pkts1"
            run_cli("review", "export", "--workspace", str(ws), "--task", "green-confirm", "--out", str(pkts1), "--json")
            self.assertEqual(
                _fill_and_submit(ws, pkts1, "A", "approve", ["Top-left gold square edges are sharp and clear."], "OK A")[0],
                0,
            )
            self.assertEqual(
                _fill_and_submit(ws, pkts1, "B", "approve", ["Gold patch matches requirement visually."], "OK B")[0],
                0,
            )
            p_adj1, d_adj1 = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "green-confirm", "--json")
            self.assertEqual(p_adj1.returncode, 0)
            assert d_adj1 is not None
            self.assertEqual(d_adj1["adjudication"]["outcome"], "rejected")
            self.assertIn("protected_region_violation", d_adj1["adjudication"]["reasons"])

            # Restore fixes the 1-pixel green leak back to exact baseline RGBA.
            restored = root / "restored_green.png"
            p_rst, d_rst = run_cli(
                "restore", "--workspace", str(ws), "--task", "green-confirm",
                "--output", str(restored), "--json",
            )
            self.assertEqual(p_rst.returncode, 0)
            assert d_rst is not None
            self.assertEqual(d_rst["before_protected_changed_pixels"], 1)
            self.assertEqual(d_rst["after_protected_changed_pixels"], 0)
            self.assertEqual(load_rgba_png(restored).getpixel((20, 20)), (40, 50, 70, 255))

            # Round 2 passes dual review -> approved_for_signoff.
            self.assertEqual(
                run_cli("candidate", "register", "--workspace", str(ws), "--task", "green-confirm", "--image", str(restored), "--json")[0].returncode,
                0,
            )
            pkts2 = root / "pkts2"
            run_cli("review", "export", "--workspace", str(ws), "--task", "green-confirm", "--out", str(pkts2), "--json")
            self.assertEqual(
                _fill_and_submit(ws, pkts2, "A", "approve", ["Restored gold square reads cleanly at 100% view."], "OK A2")[0],
                0,
            )
            self.assertEqual(
                _fill_and_submit(ws, pkts2, "B", "approve", ["Protected pixels restored cleanly; gold patch intact."], "OK B2")[0],
                0,
            )
            p_adj2, d_adj2 = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", "green-confirm", "--json")
            self.assertEqual(p_adj2.returncode, 0)
            assert d_adj2 is not None
            self.assertEqual(d_adj2["adjudication"]["outcome"], "approved_for_signoff")

            # Omitting `--confirm` MUST NOT sign off!
            p_noconf, d_noconf = run_cli(
                "signoff", "--workspace", str(ws), "--task", "green-confirm",
                "--signer", "author", "--json",
            )
            self.assertEqual(p_noconf.returncode, 2)
            assert d_noconf is not None
            self.assertEqual(d_noconf["error_code"], "signoff_confirmation_required")

            # Task remains approved_for_signoff and delivery is still blocked.
            _, d_st = run_cli("status", "--workspace", str(ws), "--task", "green-confirm", "--json")
            assert d_st is not None
            self.assertEqual(d_st["status"], "approved_for_signoff")
            p_dlv_early, d_dlv_early = run_cli(
                "deliver", "--workspace", str(ws), "--task", "green-confirm",
                "--out", str(root / "dlv_early"), "--json",
            )
            self.assertNotEqual(p_dlv_early.returncode, 0)
            assert d_dlv_early is not None
            self.assertEqual(d_dlv_early["error_code"], "signoff_required_before_delivery")
            self.assertFalse((root / "dlv_early").exists())

            # Explicit `--confirm` succeeds and allows clean delivery.
            p_conf, _ = run_cli(
                "signoff", "--workspace", str(ws), "--task", "green-confirm",
                "--signer", "author", "--confirm", "--json",
            )
            self.assertEqual(p_conf.returncode, 0)
            p_dlv_ok, _ = run_cli(
                "deliver", "--workspace", str(ws), "--task", "green-confirm",
                "--out", str(root / "dlv_ok"), "--json",
            )
            self.assertEqual(p_dlv_ok.returncode, 0)

    def test_corrupted_png_chunks_and_flipped_idat_crc_rejected_across_all_entries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            valid_png = make_rgba_png(root / "valid.png", size=(16, 16), fill=(30, 60, 90, 255))
            valid_bytes = valid_png.read_bytes()

            # Build corrupted PNG variants: flipped IDAT CRC, IHDR CRC, IEND CRC, trailing garbage, missing IEND, bad zlib data with valid CRC.
            bad_idat_crc_bytes = flip_png_chunk_crc_bit(valid_bytes, b"IDAT")
            bad_ihdr_crc_bytes = flip_png_chunk_crc_bit(valid_bytes, b"IHDR")
            bad_iend_crc_bytes = flip_png_chunk_crc_bit(valid_bytes, b"IEND")
            trailing_bytes = valid_bytes + b"TRAILING_GARBAGE"
            missing_iend_bytes = valid_bytes[:-12]

            # Valid CRC on IDAT chunk, but corrupted zlib payload inside IDAT (verifies actual pixel decode!).
            def _corrupt_idat_payload_with_valid_crc(raw: bytes) -> bytes:
                out = bytearray(b"\x89PNG\r\n\x1a\n")
                off = 8
                while off < len(raw):
                    clen = struct.unpack_from(">I", raw, off)[0]
                    ctype = raw[off + 4 : off + 8]
                    cdata = bytearray(raw[off + 8 : off + 8 + clen])
                    if ctype == b"IDAT" and cdata:
                        cdata[len(cdata) // 2] ^= 0xFF
                    out += struct.pack(">I", len(cdata)) + ctype + bytes(cdata)
                    out += struct.pack(">I", zlib.crc32(ctype + bytes(cdata)) & 0xFFFFFFFF)
                    off += 12 + clen
                return bytes(out)

            bad_zlib_bytes = _corrupt_idat_payload_with_valid_crc(valid_bytes)

            corrupted_files: list[Path] = []
            for name, payload in (
                ("bad_idat_crc.png", bad_idat_crc_bytes),
                ("bad_ihdr_crc.png", bad_ihdr_crc_bytes),
                ("bad_iend_crc.png", bad_iend_crc_bytes),
                ("trailing.png", trailing_bytes),
                ("missing_iend.png", missing_iend_bytes),
                ("bad_zlib.png", bad_zlib_bytes),
            ):
                p = root / name
                p.write_bytes(payload)
                corrupted_files.append(p)

            # Every direct imaging.py entry rejects all corrupted PNGs!
            for bad_p in corrupted_files:
                raw_bad = bad_p.read_bytes()
                with self.assertRaises(ValidationError) as ctx_i:
                    inspect_png(bad_p)
                self.assertEqual(ctx_i.exception.code, "invalid_png_file", bad_p.name)

                with self.assertRaises(ValidationError) as ctx_ib:
                    inspect_png_bytes(raw_bad, label=bad_p.name)
                self.assertEqual(ctx_ib.exception.code, "invalid_png_file", bad_p.name)

                with self.assertRaises(ValidationError) as ctx_ri:
                    read_and_inspect_png(bad_p)
                self.assertEqual(ctx_ri.exception.code, "invalid_png_file", bad_p.name)

                with self.assertRaises(IntegrityError) as ctx_l:
                    load_rgba_png(bad_p)
                self.assertEqual(ctx_l.exception.code, "corrupted_png", bad_p.name)

                with self.assertRaises(IntegrityError) as ctx_lb:
                    load_rgba_png_bytes(raw_bad, label=bad_p.name)
                self.assertEqual(ctx_lb.exception.code, "corrupted_png", bad_p.name)

                with self.assertRaises(IntegrityError) as ctx_ws:
                    write_stripped_png(bad_p, root / f"strip_{bad_p.name}")
                self.assertEqual(ctx_ws.exception.code, "corrupted_png", bad_p.name)

                with self.assertRaises(IntegrityError) as ctx_cmp:
                    compare_protected_region(valid_png, bad_p, EditRect(0, 0, 8, 8))
                self.assertEqual(ctx_cmp.exception.code, "corrupted_png", bad_p.name)

                with self.assertRaises(IntegrityError) as ctx_rst:
                    restore_outside_edit_rect(valid_png, bad_p, EditRect(0, 0, 8, 8), root / f"rst_{bad_p.name}")
                self.assertEqual(ctx_rst.exception.code, "corrupted_png", bad_p.name)

            # CLI entries reject flipped IDAT CRC and corrupted zlib IDAT without tracebacks.
            bad_idat_file = root / "bad_idat_crc.png"
            bad_zlib_file = root / "bad_zlib.png"
            for bad_cli_png in (bad_idat_file, bad_zlib_file):
                p_tb, d_tb = run_cli(
                    "task", "create", "--workspace", str(ws), "--task-id", f"crc-b-{bad_cli_png.stem}",
                    "--goal", "Reject corrupted PNG baseline", "--baseline", str(bad_cli_png),
                    "--requirement", "Valid PNG only", "--max-reworks", "1", "--json",
                )
                self.assertEqual(p_tb.returncode, 2)
                self.assertNotIn("Traceback", p_tb.stderr)
                assert d_tb is not None
                self.assertEqual(d_tb["error_code"], "invalid_png_file")

                p_tr, d_tr = run_cli(
                    "task", "create", "--workspace", str(ws), "--task-id", f"crc-r-{bad_cli_png.stem}",
                    "--goal", "Reject corrupted PNG ref", "--reference", str(bad_cli_png),
                    "--max-reworks", "1", "--json",
                )
                self.assertEqual(p_tr.returncode, 2)
                assert d_tr is not None
                self.assertEqual(d_tr["error_code"], "invalid_png_file")

            self.assertEqual(
                run_cli(
                    "task", "create", "--workspace", str(ws), "--task-id", "crc-ok",
                    "--goal", "Valid PNG task", "--baseline", str(valid_png),
                    "--requirement", "Valid PNG only", "--max-reworks", "1", "--json",
                )[0].returncode,
                0,
            )
            p_cand, d_cand = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", "crc-ok", "--image", str(bad_idat_file), "--json",
            )
            self.assertEqual(p_cand.returncode, 2)
            assert d_cand is not None
            self.assertEqual(d_cand["error_code"], "invalid_png_file")

            run_cli("gen", "request", "--workspace", str(ws), "--task", "crc-ok", "--key", "gk-crc", "--prompt", "Valid PNG", "--json")
            p_gr, d_gr = run_cli(
                "gen", "receipt", "--workspace", str(ws), "--task", "crc-ok",
                "--key", "gk-crc", "--status", "delivered", "--artifact", str(bad_idat_file), "--json",
            )
            self.assertEqual(p_gr.returncode, 2)
            assert d_gr is not None
            self.assertEqual(d_gr["error_code"], "invalid_png_file")

    def test_concurrent_delivery_and_packet_export_dir_claim_symlink_and_retry(self) -> None:
        def _prepare_signed_off_task(ws: Path, root: Path, task_id: str, fill: tuple[int, int, int, int]) -> str:
            img = make_rgba_png(root / f"{task_id}.png", size=(16, 16), fill=fill)
            self.assertEqual(
                run_cli(
                    "task", "create", "--workspace", str(ws), "--task-id", task_id,
                    "--goal", f"Task {task_id}", "--requirement", "Clean uniform fill",
                    "--max-reworks", "1", "--json",
                )[0].returncode,
                0,
            )
            p_reg, d_reg = run_cli(
                "candidate", "register", "--workspace", str(ws),
                "--task", task_id, "--image", str(img), "--json",
            )
            self.assertEqual(p_reg.returncode, 0)
            assert d_reg is not None
            pkts = root / f"pkts_{task_id}"
            self.assertEqual(
                run_cli("review", "export", "--workspace", str(ws), "--task", task_id, "--out", str(pkts), "--json")[0].returncode,
                0,
            )
            self.assertEqual(_fill_and_submit(ws, pkts, "A", "approve", ["Clean uniform tone across canvas."], "OK A")[0], 0)
            self.assertEqual(_fill_and_submit(ws, pkts, "B", "approve", ["Matches clean fill requirement."], "OK B")[0], 0)
            self.assertEqual(run_cli("review", "adjudicate", "--workspace", str(ws), "--task", task_id, "--json")[0].returncode, 0)
            self.assertEqual(
                run_cli("signoff", "--workspace", str(ws), "--task", task_id, "--signer", "author", "--confirm", "--json")[0].returncode,
                0,
            )
            return str(d_reg["rgba_sha256"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws1 = root / "ws1"
            ws2 = root / "ws2"
            rgba_t1 = _prepare_signed_off_task(ws1, root, "race-t1", (200, 40, 40, 255))
            rgba_t2 = _prepare_signed_off_task(ws2, root, "race-t2", (40, 60, 220, 255))

            # 1. Symlink refusal on `deliver --out` (symlink to empty dir & dangling symlink) without touching target.
            real_empty = root / "real_empty_dlv"
            real_empty.mkdir()
            sym_dlv = root / "sym_dlv"
            sym_dlv.symlink_to(real_empty)
            p_sym, d_sym = run_cli("deliver", "--workspace", str(ws1), "--task", "race-t1", "--out", str(sym_dlv), "--json")
            self.assertEqual(p_sym.returncode, 2)
            assert d_sym is not None
            self.assertEqual(d_sym["error_code"], "output_is_symlink")
            self.assertEqual(list(real_empty.iterdir()), [])

            # 2. Deterministic white-box concurrent delivery race (barrier guarantees true overlap on same empty dir!).
            barrier_dlv = root / "barrier_empty_dlv"
            barrier_dlv.mkdir()
            store1 = WorkspaceStore(ws1)
            store2 = WorkspaceStore(ws2)

            entered_write = threading.Event()
            release_winner = threading.Event()
            orig_render = render_stripped_png_bytes

            def _slow_first_render(src_path: Path):
                if not entered_write.is_set():
                    entered_write.set()
                    release_winner.wait(timeout=5.0)
                return orig_render(src_path)

            results: dict[str, tuple[bool, Any]] = {}

            def _run_t1() -> None:
                try:
                    results["t1"] = (True, deliver_task(store1, task_id="race-t1", out_dir=barrier_dlv))
                except Exception as exc:  # noqa: BLE001
                    results["t1"] = (False, exc)

            def _run_t2() -> None:
                entered_write.wait(timeout=5.0)
                try:
                    results["t2"] = (True, deliver_task(store2, task_id="race-t2", out_dir=barrier_dlv))
                except Exception as exc:  # noqa: BLE001
                    results["t2"] = (False, exc)
                finally:
                    release_winner.set()

            with mock.patch("sfart.workflow.render_stripped_png_bytes", side_effect=_slow_first_render):
                th1 = threading.Thread(target=_run_t1)
                th2 = threading.Thread(target=_run_t2)
                th1.start()
                th2.start()
                th1.join(timeout=10.0)
                th2.join(timeout=10.0)

            self.assertTrue(results["t1"][0], f"t1 should win: {results['t1']}")
            self.assertFalse(results["t2"][0], "t2 must fail when racing on held directory")
            self.assertIsInstance(results["t2"][1], StateError)
            self.assertEqual(results["t2"][1].code, "output_dir_busy")
            # Winner's files are intact and consistent with task-1 only.
            self.assertEqual(sorted(p.name for p in barrier_dlv.iterdir()), ["final_asset.png", "manifest.json"])
            manifest_b = json.loads((barrier_dlv / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(manifest_b["task_id"], "race-t1")
            self.assertEqual(inspect_png(barrier_dlv / "final_asset.png").rgba_sha256, rgba_t1)

            # Loser (race-t2) was NOT marked delivered and can still retry cleanly!
            _, st_t2_after_loss = run_cli("status", "--workspace", str(ws2), "--task", "race-t2", "--json")
            assert st_t2_after_loss is not None
            self.assertEqual(st_t2_after_loss["status"], "signed_off")

            # 3. True multi-process race: two separate OS processes delivering two tasks to the SAME empty directory!
            ws3 = root / "ws3"
            ws4 = root / "ws4"
            rgba_t3 = _prepare_signed_off_task(ws3, root, "proc-t3", (30, 190, 60, 255))
            rgba_t4 = _prepare_signed_off_task(ws4, root, "proc-t4", (180, 50, 200, 255))
            proc_rgba_map = {"proc-t3": rgba_t3, "proc-t4": rgba_t4}

            shared_proc_dlv = root / "shared_proc_empty"
            shared_proc_dlv.mkdir()
            env = clean_subprocess_env()
            p1 = subprocess.Popen(
                [sys.executable, "-m", "sfart", "deliver", "--workspace", str(ws3), "--task", "proc-t3", "--out", str(shared_proc_dlv), "--json"],
                cwd=str(RELEASE_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            p2 = subprocess.Popen(
                [sys.executable, "-m", "sfart", "deliver", "--workspace", str(ws4), "--task", "proc-t4", "--out", str(shared_proc_dlv), "--json"],
                cwd=str(RELEASE_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            o1, e1 = p1.communicate(timeout=30)
            o2, e2 = p2.communicate(timeout=30)

            self.assertEqual([p1.returncode, p2.returncode].count(0), 1, f"rcs={[p1.returncode, p2.returncode]} o1={o1} o2={o2} e1={e1} e2={e2}")
            loser_json = json.loads((o2 if p1.returncode == 0 else o1).strip())
            self.assertIn(loser_json["error_code"], ("output_dir_busy", "output_dir_not_empty"))

            self.assertEqual(sorted(p.name for p in shared_proc_dlv.iterdir()), ["final_asset.png", "manifest.json"])
            manifest_p = json.loads((shared_proc_dlv / "manifest.json").read_text(encoding="utf-8"))
            winner_tid = manifest_p["task_id"]
            loser_tid = "proc-t4" if winner_tid == "proc-t3" else "proc-t3"
            loser_ws = ws4 if winner_tid == "proc-t3" else ws3
            self.assertEqual(manifest_p["artifact_rgba_sha256"], proc_rgba_map[winner_tid])
            self.assertEqual(inspect_png(shared_proc_dlv / "final_asset.png").rgba_sha256, proc_rgba_map[winner_tid])

            # Retry loser into a fresh empty directory succeeds ("保留重试能力").
            retry_dlv = root / "retry_loser_dlv"
            p_retry, d_retry = run_cli(
                "deliver", "--workspace", str(loser_ws), "--task", loser_tid, "--out", str(retry_dlv), "--json"
            )
            self.assertEqual(p_retry.returncode, 0, p_retry.stderr)
            assert d_retry is not None
            self.assertEqual(d_retry["artifact_rgba_sha256"], proc_rgba_map[loser_tid])

            # 3b. Same-workspace two-task concurrent delivery race on brand-new directory.
            ws_same = root / "ws_same"
            rgba_s1 = _prepare_signed_off_task(ws_same, root, "same-t1", (25, 140, 210, 255))
            rgba_s2 = _prepare_signed_off_task(ws_same, root, "same-t2", (215, 120, 30, 255))
            same_rgba_map = {"same-t1": rgba_s1, "same-t2": rgba_s2}
            shared_new_dlv = root / "shared_same_ws_new_dir"
            ps1 = subprocess.Popen(
                [sys.executable, "-m", "sfart", "deliver", "--workspace", str(ws_same), "--task", "same-t1", "--out", str(shared_new_dlv), "--json"],
                cwd=str(RELEASE_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            ps2 = subprocess.Popen(
                [sys.executable, "-m", "sfart", "deliver", "--workspace", str(ws_same), "--task", "same-t2", "--out", str(shared_new_dlv), "--json"],
                cwd=str(RELEASE_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            os1, _ = ps1.communicate(timeout=30)
            os2, _ = ps2.communicate(timeout=30)
            self.assertEqual([ps1.returncode, ps2.returncode].count(0), 1)
            manifest_s = json.loads((shared_new_dlv / "manifest.json").read_text(encoding="utf-8"))
            self.assertEqual(
                inspect_png(shared_new_dlv / "final_asset.png").rgba_sha256,
                same_rgba_map[manifest_s["task_id"]],
            )
            loser_same_tid = "same-t2" if manifest_s["task_id"] == "same-t1" else "same-t1"
            p_retry_same, _ = run_cli(
                "deliver", "--workspace", str(ws_same), "--task", loser_same_tid,
                "--out", str(root / "retry_same_ws_dlv"), "--json",
            )
            self.assertEqual(p_retry_same.returncode, 0)

            # 4. Concurrent multi-process `review export` into the same empty directory + symlink refusal + retry!
            ws_exp1 = root / "ws_exp1"
            ws_exp2 = root / "ws_exp2"
            c_exp1 = make_rgba_png(root / "ce1.png", size=(16, 16), fill=(11, 22, 33, 255))
            c_exp2 = make_rgba_png(root / "ce2.png", size=(16, 16), fill=(99, 88, 77, 255))
            for ws_e, tid_e, img_e in ((ws_exp1, "exp-t1", c_exp1), (ws_exp2, "exp-t2", c_exp2)):
                run_cli("task", "create", "--workspace", str(ws_e), "--task-id", tid_e, "--goal", "Export race", "--requirement", "Clean", "--max-reworks", "1", "--json")
                run_cli("candidate", "register", "--workspace", str(ws_e), "--task", tid_e, "--image", str(img_e), "--json")

            sym_pkts = root / "sym_pkts"
            sym_pkts.symlink_to(real_empty)
            p_sp, d_sp = run_cli("review", "export", "--workspace", str(ws_exp1), "--task", "exp-t1", "--out", str(sym_pkts), "--json")
            self.assertEqual(p_sp.returncode, 2)
            assert d_sp is not None
            self.assertEqual(d_sp["error_code"], "output_is_symlink")

            shared_pkts = root / "shared_pkts_empty"
            shared_pkts.mkdir()
            pe1 = subprocess.Popen(
                [sys.executable, "-m", "sfart", "review", "export", "--workspace", str(ws_exp1), "--task", "exp-t1", "--out", str(shared_pkts), "--json"],
                cwd=str(RELEASE_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            pe2 = subprocess.Popen(
                [sys.executable, "-m", "sfart", "review", "export", "--workspace", str(ws_exp2), "--task", "exp-t2", "--out", str(shared_pkts), "--json"],
                cwd=str(RELEASE_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            oe1, _ = pe1.communicate(timeout=30)
            oe2, _ = pe2.communicate(timeout=30)
            self.assertEqual([pe1.returncode, pe2.returncode].count(0), 1)
            loser_exp_ws = ws_exp2 if pe1.returncode == 0 else ws_exp1
            loser_exp_tid = "exp-t2" if pe1.returncode == 0 else "exp-t1"
            p_retry_exp, _ = run_cli(
                "review", "export", "--workspace", str(loser_exp_ws), "--task", loser_exp_tid,
                "--out", str(root / "retry_pkts_dir"), "--json",
            )
            self.assertEqual(p_retry_exp.returncode, 0)

            # 5. Rollback safety: ExclusiveEmptyDirClaim unlinks ONLY its own created files and NEVER deletes external files!
            rollback_dir = root / "rollback_safe_dir"
            rollback_dir.mkdir()
            external_file = rollback_dir / "external_keep.txt"
            with self.assertRaises(RuntimeError):
                with ExclusiveEmptyDirClaim(rollback_dir, label="test dir") as claim:
                    claim.write_text_exclusive("mine.txt", "created by claim\n")
                    # Simulate an external file appearing mid-flight before failure.
                    external_file.write_text("external user file\n", encoding="utf-8")
                    raise RuntimeError("simulated crash before commit")
            self.assertFalse((rollback_dir / "mine.txt").exists())
            self.assertTrue(external_file.is_file())
            self.assertEqual(external_file.read_text(encoding="utf-8"), "external user file\n")


if __name__ == "__main__":
    unittest.main()
