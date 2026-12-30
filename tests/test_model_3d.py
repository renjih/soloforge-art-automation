"""Tests for read-only GLB structural inspection, corruption rejection, 2D gate, and 3D render dual blind review."""

from __future__ import annotations

import json
import struct
import tempfile
import unittest
import zlib
from pathlib import Path
from unittest import mock

from sfart.db import WorkspaceStore
from sfart.errors import IntegrityError, StateError
from sfart.glb import inspect_glb
from sfart.model3d import add_model_render
from sfart.workflow import reverify_approved_2d_concept
from tests.helpers import (
    build_glb_bytes,
    build_minimal_valid_glb,
    flip_png_chunk_crc_bit,
    make_16bit_png,
    make_animated_gif,
    make_apng,
    make_jpeg,
    make_png_decompression_bomb_bytes,
    make_rgba_png,
    run_cli,
)


def _approve_2d_task(ws: Path, root: Path, task_id: str) -> None:
    concept = make_rgba_png(root / f"{task_id}_concept.png", size=(32, 32), fill=(30, 50, 70, 255))
    run_cli(
        "task", "create", "--workspace", str(ws), "--task-id", task_id,
        "--goal", "Approved 2D concept lantern", "--requirement", "Clean silhouette and brass details",
        "--max-reworks", "2", "--json",
    )
    run_cli("candidate", "register", "--workspace", str(ws), "--task", task_id, "--image", str(concept), "--json")
    pkts = root / f"{task_id}_2d_pkts"
    run_cli("review", "export", "--workspace", str(ws), "--task", task_id, "--out", str(pkts), "--json")
    for seat in ("A", "B"):
        tpl = json.loads((pkts / f"seat_{seat.lower()}" / "response_template.json").read_text(encoding="utf-8"))
        tpl["verdict"] = "approve"
        tpl["evidence"] = [f"2D concept silhouette and proportions read clearly in Seat {seat}."]
        tpl["summary"] = "Approved 2D concept"
        rf = pkts / f"seat_{seat.lower()}" / "done.json"
        rf.write_text(json.dumps(tpl), encoding="utf-8")
        proc, _ = run_cli("review", "submit", "--workspace", str(ws), "--report", str(rf), "--json")
        assert proc.returncode == 0
    proc, _ = run_cli("review", "adjudicate", "--workspace", str(ws), "--task", task_id, "--json")
    assert proc.returncode == 0
    proc, _ = run_cli(
        "signoff", "--workspace", str(ws), "--task", task_id,
        "--signer", "author", "--confirm", "--json",
    )
    assert proc.returncode == 0


class Model3DAndGlbTests(unittest.TestCase):
    def test_valid_self_contained_glb_inspection_and_unverified_items(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tex = make_rgba_png(root / "tex.png", size=(8, 8), fill=(200, 120, 40, 255))
            glb = build_minimal_valid_glb(root / "valid.glb", embed_png_bytes=tex.read_bytes())

            proc, data = run_cli("model", "inspect", str(glb), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            assert data is not None
            self.assertTrue(data["valid_structure"])
            self.assertEqual(data["structure_status"], "valid_structure")
            # Structural readability NEVER marks art approved!
            self.assertEqual(data["art_approval_status"], "not_evaluated_requires_render_blind_review")
            self.assertEqual(data["summary"]["mesh_count"], 1)
            self.assertEqual(data["summary"]["vertex_count"], 3)
            self.assertEqual(data["summary"]["triangle_count"], 1)
            self.assertEqual(data["summary"]["image_count"], 1)
            self.assertTrue(data["summary"]["is_self_contained"])

            unverified_ids = {item["id"] for item in data["unverified_items"]}
            self.assertIn("hand_and_anatomy_correctness", unverified_ids)
            self.assertIn("visual_silhouette_and_proportions", unverified_ids)
            self.assertIn("rigging_and_deformation", unverified_ids)

    def test_corrupted_and_non_self_contained_glbs_always_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            valid_glb = build_minimal_valid_glb(root / "good.glb")
            good_bytes = valid_glb.read_bytes()

            cases: list[tuple[str, bytes, str]] = []

            # 1. Wrong magic bytes.
            cases.append(("bad_magic.glb", b"NOPE" + good_bytes[4:], "invalid_glb_magic"))

            # 2. Wrong GLB version (1 instead of 2).
            cases.append(
                ("bad_ver.glb", struct.pack("<4sII", b"glTF", 1, len(good_bytes)) + good_bytes[12:], "unsupported_glb_version")
            )

            # 3. Truncated file (length mismatch).
            cases.append(("truncated.glb", good_bytes[:-4], "glb_length_mismatch"))

            # 4. Trailing garbage bytes.
            cases.append(("trailing.glb", good_bytes + b"JUNK", "glb_length_mismatch"))

            # 5. First chunk is BIN instead of JSON.
            bad_first = struct.pack("<4sII", b"glTF", 2, 20) + struct.pack("<II", 0, 0x004E4942)
            cases.append(("first_not_json.glb", bad_first, "first_chunk_not_json"))

            # 6. Invalid JSON syntax inside JSON chunk.
            bad_json_body = b"{not-json   "
            bad_json_glb = (
                struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(bad_json_body))
                + struct.pack("<II", len(bad_json_body), 0x4E4F534A)
                + bad_json_body
            )
            cases.append(("invalid_json.glb", bad_json_glb, "invalid_json_chunk"))

            # 7. External buffer URI (NOT self-contained!).
            ext_buf_gltf = {
                "asset": {"version": "2.0"},
                "buffers": [{"uri": "external.bin", "byteLength": 36}],
                "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": 36}],
                "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}],
                "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
            }
            cases.append(("ext_buf.glb", build_glb_bytes(ext_buf_gltf), "non_self_contained_buffer_uri"))

            # 8. External image URI (NOT self-contained!).
            pos_bin = b"".join(struct.pack("<3f", x, y, 0.0) for x, y in ((0, 0), (1, 0), (0, 1)))
            ext_img_gltf = {
                "asset": {"version": "2.0"},
                "buffers": [{"byteLength": len(pos_bin)}],
                "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bin)}],
                "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}],
                "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
                "images": [{"uri": "albedo.png"}],
            }
            cases.append(("ext_img.glb", build_glb_bytes(ext_img_gltf, pos_bin), "non_self_contained_image_uri"))

            # 9. Corrupted embedded PNG texture bytes.
            bad_tex_glb = build_minimal_valid_glb(root / "bad_tex.glb", embed_png_bytes=b"NOT_A_REAL_PNG")
            cases.append(("bad_embedded_png.glb", bad_tex_glb.read_bytes(), "corrupted_embedded_image"))

            # 10. Out-of-range vertex index.
            bad_idx_glb = build_minimal_valid_glb(root / "bad_idx.glb", indices=[0, 1, 99])
            cases.append(("bad_index.glb", bad_idx_glb.read_bytes(), "index_out_of_range"))

            # 11. NaN coordinate in POSITION vertex buffer.
            nan_glb = build_minimal_valid_glb(
                root / "nan.glb",
                vertices=[(0.0, 0.0, 0.0), (float("nan"), 0.0, 0.0), (0.0, 1.0, 0.0)],
            )
            cases.append(("nan_vertex.glb", nan_glb.read_bytes(), "non_finite_vertex_position"))

            # 12. Cyclic node hierarchy.
            cyc_gltf = {
                "asset": {"version": "2.0"},
                "buffers": [{"byteLength": len(pos_bin)}],
                "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bin)}],
                "accessors": [{"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"}],
                "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
                "nodes": [{"mesh": 0, "children": [1]}, {"children": [0]}],
            }
            cases.append(("node_cycle.glb", build_glb_bytes(cyc_gltf, pos_bin), "node_hierarchy_cycle"))

            for fname, blob, expected_code in cases:
                p = root / fname
                p.write_bytes(blob)
                res = inspect_glb(p)
                self.assertFalse(res.valid, f"Corrupted GLB {fname} should NOT pass")
                self.assertEqual(res.structure_status, "corrupted")
                self.assertEqual(res.art_approval_status, "blocked_corrupted_glb")
                codes = [e["code"] for e in res.errors]
                self.assertIn(expected_code, codes, f"{fname} expected {expected_code}, got {codes}")

                # CLI also exits non-zero.
                proc, data = run_cli("model", "inspect", str(p), "--json")
                self.assertNotEqual(proc.returncode, 0, f"CLI should fail for {fname}")
                assert data is not None
                self.assertFalse(data["valid_structure"])

    def test_2d_gate_and_3d_render_dual_blind_review_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            glb = build_minimal_valid_glb(root / "lantern.glb")
            bad_glb = build_minimal_valid_glb(root / "broken.glb", indices=[0, 1, 42])

            # Task WITHOUT 2D concept approval -> registering GLB MUST FAIL!
            run_cli(
                "task", "create", "--workspace", str(ws), "--task-id", "unapproved-2d",
                "--goal", "Not approved yet", "--requirement", "Clean silhouette", "--max-reworks", "1", "--json",
            )
            p_gate, d_gate = run_cli(
                "model", "register", "--workspace", str(ws),
                "--task", "unapproved-2d", "--glb", str(glb), "--json",
            )
            self.assertNotEqual(p_gate.returncode, 0)
            assert d_gate is not None
            self.assertEqual(d_gate["error_code"], "concept_art_not_approved")

            # Approve 2D concept art first.
            _approve_2d_task(ws, root, "approved-2d")

            # Corrupted GLB rejected even after 2D approval!
            p_bad, d_bad = run_cli(
                "model", "register", "--workspace", str(ws),
                "--task", "approved-2d", "--glb", str(bad_glb), "--json",
            )
            self.assertNotEqual(p_bad.returncode, 0)
            assert d_bad is not None
            self.assertEqual(d_bad["error_code"], "glb_corrupted")

            # Valid self-contained GLB registers in awaiting_renders (NOT approved!).
            p_reg, d_reg = run_cli(
                "model", "register", "--workspace", str(ws),
                "--task", "approved-2d", "--glb", str(glb), "--model-id", "mdl-lantern", "--json",
            )
            self.assertEqual(p_reg.returncode, 0, p_reg.stderr)
            assert d_reg is not None
            self.assertEqual(d_reg["structure_status"], "valid_structure")
            self.assertEqual(d_reg["approval_status"], "awaiting_renders")
            self.assertEqual(d_reg["art_approval_status"], "not_evaluated_requires_render_blind_review")

            # Attempting 3D sign-off with zero render views MUST FAIL (readable GLB != art pass!).
            p_early, d_early = run_cli(
                "model", "signoff", "--workspace", str(ws),
                "--task", "approved-2d", "--model-id", "mdl-lantern",
                "--signer", "author", "--confirm", "--ack-unverified", "--json",
            )
            self.assertNotEqual(p_early.returncode, 0)
            assert d_early is not None
            self.assertEqual(d_early["error_code"], "no_renders_reviewed")

            # Register two rendered PNG views: front and closeup_hands.
            render_front = make_rgba_png(root / "render_front.png", size=(32, 32), fill=(50, 70, 90, 255))
            render_hands = make_rgba_png(root / "render_hands.png", size=(32, 32), fill=(60, 80, 100, 255))

            for view, img in (("front", render_front), ("closeup_hands", render_hands)):
                p_add, _ = run_cli(
                    "model", "render-add", "--workspace", str(ws),
                    "--task", "approved-2d", "--model-id", "mdl-lantern",
                    "--view", view, "--image", str(img), "--json",
                )
                self.assertEqual(p_add.returncode, 0)

            # Export blind review packets for `front`; verify Seat B gets approved 2D concept as reference_01.png!
            pkts_front = root / "pkts_front"
            p_exp, _ = run_cli(
                "model", "render-export", "--workspace", str(ws),
                "--task", "approved-2d", "--model-id", "mdl-lantern",
                "--view", "front", "--out", str(pkts_front), "--json",
            )
            self.assertEqual(p_exp.returncode, 0)
            self.assertFalse((pkts_front / "seat_a" / "reference_01.png").exists())
            self.assertTrue((pkts_front / "seat_b" / "reference_01.png").is_file())

            # Cross-scope guard: submitting a 3D render receipt via 2D `review submit` MUST FAIL!
            tpl_a = json.loads((pkts_front / "seat_a" / "response_template.json").read_text(encoding="utf-8"))
            tpl_a["verdict"] = "approve"
            tpl_a["evidence"] = ["Front silhouette proportions match cleanly with sharp trim."]
            tpl_a["summary"] = "Front view clean"
            front_a_file = pkts_front / "seat_a" / "done.json"
            front_a_file.write_text(json.dumps(tpl_a), encoding="utf-8")

            p_cross_scope, d_cross_scope = run_cli(
                "review", "submit", "--workspace", str(ws), "--report", str(front_a_file), "--json"
            )
            self.assertNotEqual(p_cross_scope.returncode, 0)
            assert d_cross_scope is not None
            self.assertEqual(d_cross_scope["error_code"], "scope_mismatch")

            # Submit properly via `model render-submit` for both views and adjudicate!
            for view, pkts_dir in (("front", pkts_front), ("closeup_hands", root / "pkts_hands")):
                if view != "front":
                    p_e2, _ = run_cli(
                        "model", "render-export", "--workspace", str(ws),
                        "--task", "approved-2d", "--model-id", "mdl-lantern",
                        "--view", view, "--out", str(pkts_dir), "--json",
                    )
                    self.assertEqual(p_e2.returncode, 0)
                for seat in ("A", "B"):
                    tpl = json.loads((pkts_dir / f"seat_{seat.lower()}" / "response_template.json").read_text(encoding="utf-8"))
                    tpl["verdict"] = "approve"
                    tpl["evidence"] = [f"Rendered {view} view geometry and fine edges read cleanly in Seat {seat}."]
                    tpl["summary"] = f"{view} approved"
                    rf = pkts_dir / f"seat_{seat.lower()}" / "done.json"
                    rf.write_text(json.dumps(tpl), encoding="utf-8")
                    p_s, _ = run_cli("model", "render-submit", "--workspace", str(ws), "--report", str(rf), "--json")
                    self.assertEqual(p_s.returncode, 0)
                p_adj, adj_data = run_cli(
                    "model", "render-adjudicate", "--workspace", str(ws),
                    "--task", "approved-2d", "--model-id", "mdl-lantern",
                    "--view", view, "--json",
                )
                self.assertEqual(p_adj.returncode, 0)
                assert adj_data is not None
                self.assertEqual(adj_data["adjudication"]["outcome"], "approved_for_signoff")

            # Signoff without --ack-unverified MUST FAIL!
            p_noack, d_noack = run_cli(
                "model", "signoff", "--workspace", str(ws),
                "--task", "approved-2d", "--model-id", "mdl-lantern",
                "--signer", "author", "--confirm", "--json",
            )
            self.assertNotEqual(p_noack.returncode, 0)
            assert d_noack is not None
            self.assertEqual(d_noack["error_code"], "unverified_items_ack_required")

            # Tampering with stored GLB blob on disk BEFORE signoff MUST FAIL!
            glb_sha = d_reg["file_sha256"]
            glb_blob = ws / "blobs" / glb_sha[:2] / f"{glb_sha}.glb"
            orig_glb_bytes = glb_blob.read_bytes()
            glb_blob.write_bytes(b"CORRUPTED_GLB_BYTES")
            p_tamp, d_tamp = run_cli(
                "model", "signoff", "--workspace", str(ws),
                "--task", "approved-2d", "--model-id", "mdl-lantern",
                "--signer", "author", "--confirm", "--ack-unverified", "--json",
            )
            self.assertNotEqual(p_tamp.returncode, 0)
            assert d_tamp is not None
            self.assertEqual(d_tamp["error_code"], "stored_blob_tampered")
            glb_blob.write_bytes(orig_glb_bytes)

            # Signoff WITH --confirm and --ack-unverified succeeds and records unverified items transparently!
            p_ok, d_ok = run_cli(
                "model", "signoff", "--workspace", str(ws),
                "--task", "approved-2d", "--model-id", "mdl-lantern",
                "--signer", "author", "--confirm", "--ack-unverified", "--json",
            )
            self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
            assert d_ok is not None
            self.assertEqual(d_ok["approval_status"], "signed_off")
            self.assertEqual(sorted(d_ok["signoff"]["approved_views"]), ["closeup_hands", "front"])
            self.assertIn("hand_and_anatomy_correctness", d_ok["signoff"]["acknowledged_unverified_item_ids"])

            # Verify `model status` reports summary, approved views, and unverified items.
            p_ms, d_ms = run_cli(
                "model", "status", "--workspace", str(ws),
                "--task", "approved-2d", "--model-id", "mdl-lantern", "--json",
            )
            self.assertEqual(p_ms.returncode, 0)
            assert d_ms is not None
            self.assertEqual(d_ms["approval_status"], "signed_off")
            self.assertEqual(len(d_ms["renders"]), 2)
            self.assertGreaterEqual(len(d_ms["unverified_items"]), 5)

    def test_3d_signed_off_immutability_and_pre_signoff_concept_and_render_reverification(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            _approve_2d_task(ws, root, "imm-2d")
            glb = build_minimal_valid_glb(root / "mesh.glb")

            p_reg, _ = run_cli(
                "model", "register", "--workspace", str(ws),
                "--task", "imm-2d", "--glb", str(glb), "--model-id", "mdl-imm", "--json",
            )
            self.assertEqual(p_reg.returncode, 0)

            render_front = make_rgba_png(root / "front.png", size=(32, 32), fill=(80, 90, 100, 255))
            p_add, d_add = run_cli(
                "model", "render-add", "--workspace", str(ws),
                "--task", "imm-2d", "--model-id", "mdl-imm",
                "--view", "front", "--image", str(render_front), "--json",
            )
            self.assertEqual(p_add.returncode, 0)
            assert d_add is not None
            render_sha = d_add["file_sha256"]

            pkts = root / "pkts"
            run_cli(
                "model", "render-export", "--workspace", str(ws),
                "--task", "imm-2d", "--model-id", "mdl-imm",
                "--view", "front", "--out", str(pkts), "--json",
            )
            for seat in ("A", "B"):
                tpl = json.loads((pkts / f"seat_{seat.lower()}" / "response_template.json").read_text(encoding="utf-8"))
                tpl["verdict"] = "approve"
                tpl["evidence"] = [f"Front rendered silhouette and surface edges verified cleanly in Seat {seat}."]
                tpl["summary"] = "Approved"
                rf = pkts / f"seat_{seat.lower()}" / "done.json"
                rf.write_text(json.dumps(tpl), encoding="utf-8")
                p_s, _ = run_cli("model", "render-submit", "--workspace", str(ws), "--report", str(rf), "--json")
                self.assertEqual(p_s.returncode, 0)

            p_adj, _ = run_cli(
                "model", "render-adjudicate", "--workspace", str(ws),
                "--task", "imm-2d", "--model-id", "mdl-imm", "--view", "front", "--json",
            )
            self.assertEqual(p_adj.returncode, 0)

            # 1. Tamper with approved 2D concept art blob BEFORE 3D signoff -> signoff MUST FAIL!
            _, st2d = run_cli("status", "--workspace", str(ws), "--task", "imm-2d", "--json")
            assert st2d is not None
            concept_sha = st2d["active_candidate"]["file_sha256"]
            concept_blob = ws / "blobs" / concept_sha[:2] / f"{concept_sha}.png"
            orig_concept = concept_blob.read_bytes()
            make_rgba_png(concept_blob, size=(32, 32), fill=(255, 0, 0, 255))

            p_tc, d_tc = run_cli(
                "model", "signoff", "--workspace", str(ws),
                "--task", "imm-2d", "--model-id", "mdl-imm",
                "--signer", "author", "--confirm", "--ack-unverified", "--json",
            )
            self.assertNotEqual(p_tc.returncode, 0)
            assert d_tc is not None
            self.assertEqual(d_tc["error_code"], "stored_blob_tampered")
            concept_blob.write_bytes(orig_concept)

            # 2. Tamper with 3D render blob BEFORE 3D signoff -> signoff MUST FAIL!
            render_blob = ws / "blobs" / render_sha[:2] / f"{render_sha}.png"
            orig_render = render_blob.read_bytes()
            make_rgba_png(render_blob, size=(32, 32), fill=(0, 255, 0, 255))

            p_tr, d_tr = run_cli(
                "model", "signoff", "--workspace", str(ws),
                "--task", "imm-2d", "--model-id", "mdl-imm",
                "--signer", "author", "--confirm", "--ack-unverified", "--json",
            )
            self.assertNotEqual(p_tr.returncode, 0)
            assert d_tr is not None
            self.assertEqual(d_tr["error_code"], "stored_blob_tampered")
            render_blob.write_bytes(orig_render)

            # 3. Clean signoff succeeds -> model becomes immutable 'signed_off'.
            p_so, d_so = run_cli(
                "model", "signoff", "--workspace", str(ws),
                "--task", "imm-2d", "--model-id", "mdl-imm",
                "--signer", "author", "--confirm", "--ack-unverified", "--json",
            )
            self.assertEqual(p_so.returncode, 0)
            assert d_so is not None
            self.assertEqual(d_so["approval_status"], "signed_off")

            # 4. Re-running render-adjudicate MUST FAIL and MUST NOT downgrade signed_off back to ready_for_signoff!
            p_readj, d_readj = run_cli(
                "model", "render-adjudicate", "--workspace", str(ws),
                "--task", "imm-2d", "--model-id", "mdl-imm", "--view", "front", "--json",
            )
            self.assertNotEqual(p_readj.returncode, 0)
            assert d_readj is not None
            self.assertEqual(d_readj["error_code"], "model_already_signed_off")

            # render-export and render-add also blocked after signoff.
            p_reexp, d_reexp = run_cli(
                "model", "render-export", "--workspace", str(ws),
                "--task", "imm-2d", "--model-id", "mdl-imm", "--view", "front",
                "--out", str(root / "pkts_after_signoff"), "--reissue", "--json",
            )
            self.assertNotEqual(p_reexp.returncode, 0)
            assert d_reexp is not None
            self.assertEqual(d_reexp["error_code"], "model_already_signed_off")

            render_back = make_rgba_png(root / "back.png", size=(32, 32), fill=(110, 120, 130, 255))
            p_add2, d_add2 = run_cli(
                "model", "render-add", "--workspace", str(ws),
                "--task", "imm-2d", "--model-id", "mdl-imm",
                "--view", "back", "--image", str(render_back), "--json",
            )
            self.assertNotEqual(p_add2.returncode, 0)
            assert d_add2 is not None
            self.assertEqual(d_add2["error_code"], "model_already_signed_off")

            # Confirm approval_status is STILL 'signed_off'!
            _, d_ms = run_cli(
                "model", "status", "--workspace", str(ws),
                "--task", "imm-2d", "--model-id", "mdl-imm", "--json",
            )
            assert d_ms is not None
            self.assertEqual(d_ms["approval_status"], "signed_off")

    def test_3d_single_inflight_render_duplicate_views_animated_png_and_partial_reissue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            _approve_2d_task(ws, root, "seq-2d")
            glb = build_minimal_valid_glb(root / "mesh.glb")
            run_cli(
                "model", "register", "--workspace", str(ws),
                "--task", "seq-2d", "--glb", str(glb), "--model-id", "mdl-seq", "--json",
            )

            front_png = make_rgba_png(root / "front.png", size=(32, 32), fill=(40, 80, 120, 255))
            front_same_pixels_renamed = make_rgba_png(
                root / "pretend_side.png",
                size=(32, 32),
                fill=(40, 80, 120, 255),
                metadata={"Comment": "renamed duplicate"},
            )
            back_png = make_rgba_png(root / "back.png", size=(32, 32), fill=(120, 80, 40, 255))
            apng = make_apng(root / "render_anim.png", size=(32, 32))
            gif = make_animated_gif(root / "render_anim.gif", size=(32, 32))
            jpg = make_jpeg(root / "render_photo.jpg", size=(32, 32))

            # Animated/non-static inputs rejected by render-add.
            for bad_img, expected_code in (
                (apng, "animated_png_unsupported"),
                (gif, "animated_image_unsupported"),
                (jpg, "unsupported_image_format"),
            ):
                p_bad, d_bad = run_cli(
                    "model", "render-add", "--workspace", str(ws),
                    "--task", "seq-2d", "--model-id", "mdl-seq",
                    "--view", "badview", "--image", str(bad_img), "--json",
                )
                self.assertNotEqual(p_bad.returncode, 0)
                assert d_bad is not None
                self.assertEqual(d_bad["error_code"], expected_code)

            # Import TWO distinct views upfront -> allowed!
            for view, path in (("front", front_png), ("back", back_png)):
                p_ok, _ = run_cli(
                    "model", "render-add", "--workspace", str(ws),
                    "--task", "seq-2d", "--model-id", "mdl-seq",
                    "--view", view, "--image", str(path), "--json",
                )
                self.assertEqual(p_ok.returncode, 0)

            # Reusing the SAME pixel image under a DIFFERENT view name ('side') MUST BE REJECTED!
            p_dup_view, d_dup_view = run_cli(
                "model", "render-add", "--workspace", str(ws),
                "--task", "seq-2d", "--model-id", "mdl-seq",
                "--view", "side", "--image", str(front_same_pixels_renamed), "--json",
            )
            self.assertNotEqual(p_dup_view.returncode, 0)
            assert d_dup_view is not None
            self.assertEqual(d_dup_view["error_code"], "duplicate_render_across_views")

            # Export packets for view 1 ('front') -> succeeds.
            pkts_front = root / "pkts_front_1"
            p_exp1, _ = run_cli(
                "model", "render-export", "--workspace", str(ws),
                "--task", "seq-2d", "--model-id", "mdl-seq",
                "--view", "front", "--out", str(pkts_front), "--json",
            )
            self.assertEqual(p_exp1.returncode, 0)

            # BEFORE 'front' is adjudicated, exporting packets for 'back' MUST BE BLOCKED!
            pkts_back_early = root / "pkts_back_early"
            p_blk, d_blk = run_cli(
                "model", "render-export", "--workspace", str(ws),
                "--task", "seq-2d", "--model-id", "mdl-seq",
                "--view", "back", "--out", str(pkts_back_early), "--json",
            )
            self.assertNotEqual(p_blk.returncode, 0)
            assert d_blk is not None
            self.assertEqual(d_blk["error_code"], "another_render_in_review")
            self.assertFalse(pkts_back_early.exists())

            # Test 3D partial --reissue: Seat A rejects 'front', reissue ONLY replaces Seat B!
            tpl_a = json.loads((pkts_front / "seat_a" / "response_template.json").read_text(encoding="utf-8"))
            # Malformed subject_rgba_sha256 on render-submit returns structured error cleanly.
            bad_rep = dict(tpl_a, subject_rgba_sha256=12345, verdict="reject", evidence=["Visible seam on front collar."])
            bad_rep_file = root / "bad_3d_rep.json"
            bad_rep_file.write_text(json.dumps(bad_rep), encoding="utf-8")
            p_malf, d_malf = run_cli("model", "render-submit", "--workspace", str(ws), "--report", str(bad_rep_file), "--json")
            self.assertEqual(p_malf.returncode, 2)
            self.assertNotIn("Traceback", p_malf.stderr)
            assert d_malf is not None
            self.assertEqual(d_malf["error_code"], "invalid_subject_rgba_sha256")

            tpl_a["verdict"] = "reject"
            tpl_a["evidence"] = ["Visible pinching artifact near front brass handle mount."]
            tpl_a["summary"] = "Front reject A"
            rep_a = root / "front_a.json"
            rep_a.write_text(json.dumps(tpl_a), encoding="utf-8")
            p_sa, _ = run_cli("model", "render-submit", "--workspace", str(ws), "--report", str(rep_a), "--json")
            self.assertEqual(p_sa.returncode, 0)

            pkts_front_re = root / "pkts_front_reissue"
            p_re, d_re = run_cli(
                "model", "render-export", "--workspace", str(ws),
                "--task", "seq-2d", "--model-id", "mdl-seq",
                "--view", "front", "--out", str(pkts_front_re), "--reissue", "--json",
            )
            self.assertEqual(p_re.returncode, 0, p_re.stderr)
            assert d_re is not None
            self.assertEqual(d_re["exported_seats"], ["B"])
            self.assertEqual(d_re["preserved_submitted_seats"], ["A"])
            self.assertFalse((pkts_front_re / "seat_a").exists())
            self.assertTrue((pkts_front_re / "seat_b" / "response_template.json").is_file())

            # Old Seat B is expired; Seat A original replay is idempotent.
            p_rep_a, d_rep_a = run_cli("model", "render-submit", "--workspace", str(ws), "--report", str(rep_a), "--json")
            self.assertEqual(p_rep_a.returncode, 0)
            assert d_rep_a is not None
            self.assertTrue(d_rep_a["idempotent_replay"])

            tpl_b_old = json.loads((pkts_front / "seat_b" / "response_template.json").read_text(encoding="utf-8"))
            tpl_b_old["verdict"] = "approve"
            tpl_b_old["evidence"] = ["Old Seat B should be rejected as expired."]
            rep_b_old = root / "front_b_old.json"
            rep_b_old.write_text(json.dumps(tpl_b_old), encoding="utf-8")
            p_old_b, d_old_b = run_cli("model", "render-submit", "--workspace", str(ws), "--report", str(rep_b_old), "--json")
            self.assertNotEqual(p_old_b.returncode, 0)
            assert d_old_b is not None
            self.assertEqual(d_old_b["error_code"], "expired_receipt")

            # Submit new Seat B with APPROVE -> still BEFORE adjudicate, 'back' export STILL blocked!
            tpl_b_new = json.loads((pkts_front_re / "seat_b" / "response_template.json").read_text(encoding="utf-8"))
            tpl_b_new["verdict"] = "approve"
            tpl_b_new["evidence"] = ["Overall silhouette matches approved 2D concept art."]
            rep_b_new = root / "front_b_new.json"
            rep_b_new.write_text(json.dumps(tpl_b_new), encoding="utf-8")
            p_sb, _ = run_cli("model", "render-submit", "--workspace", str(ws), "--report", str(rep_b_new), "--json")
            self.assertEqual(p_sb.returncode, 0)

            p_blk2, d_blk2 = run_cli(
                "model", "render-export", "--workspace", str(ws),
                "--task", "seq-2d", "--model-id", "mdl-seq",
                "--view", "back", "--out", str(pkts_back_early), "--json",
            )
            self.assertNotEqual(p_blk2.returncode, 0)
            assert d_blk2 is not None
            self.assertEqual(d_blk2["error_code"], "another_render_in_review")

            # Both seats submitted -> --reissue MUST BE REFUSED!
            p_re_full, d_re_full = run_cli(
                "model", "render-export", "--workspace", str(ws),
                "--task", "seq-2d", "--model-id", "mdl-seq",
                "--view", "front", "--out", str(root / "pkts_front_full"), "--reissue", "--json",
            )
            self.assertNotEqual(p_re_full.returncode, 0)
            assert d_re_full is not None
            self.assertEqual(d_re_full["error_code"], "all_seats_already_submitted")

            # Adjudicate 'front' -> MUST be needs_human_check because Seat A rejected and Seat B approved!
            p_adj_f, d_adj_f = run_cli(
                "model", "render-adjudicate", "--workspace", str(ws),
                "--task", "seq-2d", "--model-id", "mdl-seq", "--view", "front", "--json",
            )
            self.assertEqual(p_adj_f.returncode, 0)
            assert d_adj_f is not None
            self.assertEqual(d_adj_f["adjudication"]["outcome"], "needs_human_check")

            # NOW that 'front' is adjudicated, exporting packets for 'back' SUCCEEDS!
            pkts_back = root / "pkts_back_ok"
            p_exp_back, _ = run_cli(
                "model", "render-export", "--workspace", str(ws),
                "--task", "seq-2d", "--model-id", "mdl-seq",
                "--view", "back", "--out", str(pkts_back), "--json",
            )
            self.assertEqual(p_exp_back.returncode, 0, p_exp_back.stderr)

    def test_glb_missing_data_unsupported_features_no_active_instance_and_crash_resistance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            _approve_2d_task(ws, root, "glb-2d")

            pos_bin = b"".join(struct.pack("<3f", *v) for v in ((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)))
            idx_bin = b"".join(struct.pack("<H", i) for i in (0, 1, 2)) + b"\x00\x00"
            base_bin = pos_bin + idx_bin

            # --- A. POSITION or indices without actual backing bufferView data MUST NOT report valid ---
            no_pos_data = {
                "asset": {"version": "2.0"},
                "scene": 0,
                "scenes": [{"nodes": [0]}],
                "nodes": [{"mesh": 0}],
                "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
                "buffers": [{"byteLength": len(idx_bin)}],
                "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(idx_bin)}],
                "accessors": [
                    {"componentType": 5126, "count": 3, "type": "VEC3"},  # No bufferView!
                    {"bufferView": 0, "componentType": 5123, "count": 3, "type": "SCALAR"},
                ],
            }
            p_nopos = root / "no_pos_data.glb"
            p_nopos.write_bytes(build_glb_bytes(no_pos_data, idx_bin))
            r_nopos = inspect_glb(p_nopos)
            self.assertFalse(r_nopos.valid)
            self.assertIn("position_no_buffer_data", [e["code"] for e in r_nopos.errors])

            no_idx_data = {
                "asset": {"version": "2.0"},
                "scene": 0,
                "scenes": [{"nodes": [0]}],
                "nodes": [{"mesh": 0}],
                "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
                "buffers": [{"byteLength": len(pos_bin)}],
                "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bin)}],
                "accessors": [
                    {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
                    {"componentType": 5123, "count": 3, "type": "SCALAR"},  # No bufferView!
                ],
            }
            p_noidx = root / "no_idx_data.glb"
            p_noidx.write_bytes(build_glb_bytes(no_idx_data, pos_bin))
            r_noidx = inspect_glb(p_noidx)
            self.assertFalse(r_noidx.valid)
            self.assertIn("indices_no_buffer_data", [e["code"] for e in r_noidx.errors])

            # --- B. Unsupported features (sparse, Draco/Meshopt compression, KTX2, APNG, extra chunk) -> unsupported + non-zero + register refused ---
            sp_idx_bytes = struct.pack("<H", 0) + b"\x00\x00"
            sp_val_bytes = struct.pack("<3f", 0.5, 0.5, 0.0)
            sp_bin = base_bin + sp_idx_bytes + sp_val_bytes
            sparse_gltf = {
                "asset": {"version": "2.0"},
                "scene": 0,
                "scenes": [{"nodes": [0]}],
                "nodes": [{"mesh": 0}],
                "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
                "buffers": [{"byteLength": len(sp_bin)}],
                "bufferViews": [
                    {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bin)},
                    {"buffer": 0, "byteOffset": len(pos_bin), "byteLength": 6},
                    {"buffer": 0, "byteOffset": len(base_bin), "byteLength": 2},
                    {"buffer": 0, "byteOffset": len(base_bin) + 4, "byteLength": len(sp_val_bytes)},
                ],
                "accessors": [
                    {
                        "bufferView": 0,
                        "componentType": 5126,
                        "count": 3,
                        "type": "VEC3",
                        "min": [0.0, 0.0, 0.0],
                        "max": [1.0, 1.0, 0.0],
                        "sparse": {
                            "count": 1,
                            "indices": {"bufferView": 2, "componentType": 5123},
                            "values": {"bufferView": 3},
                        },
                    },
                    {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
                ],
            }
            p_sparse = root / "sparse.glb"
            p_sparse.write_bytes(build_glb_bytes(sparse_gltf, sp_bin))

            draco_gltf = {
                "asset": {"version": "2.0"},
                "extensionsUsed": ["KHR_draco_mesh_compression"],
                "extensionsRequired": ["KHR_draco_mesh_compression"],
                "scene": 0,
                "scenes": [{"nodes": [0]}],
                "nodes": [{"mesh": 0}],
                "meshes": [
                    {
                        "primitives": [
                            {
                                "attributes": {"POSITION": 0},
                                "indices": 1,
                                "extensions": {
                                    "KHR_draco_mesh_compression": {"bufferView": 0, "attributes": {"POSITION": 0}}
                                },
                            }
                        ]
                    }
                ],
                "buffers": [{"byteLength": 16}],
                "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": 16}],
                "accessors": [
                    {
                        "componentType": 5126,
                        "count": 3,
                        "type": "VEC3",
                        "min": [0.0, 0.0, 0.0],
                        "max": [1.0, 1.0, 0.0],
                    },
                    {"componentType": 5123, "count": 3, "type": "SCALAR"},
                ],
            }
            p_draco = root / "draco.glb"
            p_draco.write_bytes(build_glb_bytes(draco_gltf, b"\x00" * 16))

            ktx_bin = base_bin + b"KTX2FAKE"
            ktx_gltf = {
                "asset": {"version": "2.0"},
                "scene": 0,
                "scenes": [{"nodes": [0]}],
                "nodes": [{"mesh": 0}],
                "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
                "buffers": [{"byteLength": len(ktx_bin)}],
                "bufferViews": [
                    {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bin)},
                    {"buffer": 0, "byteOffset": len(pos_bin), "byteLength": 6},
                    {"buffer": 0, "byteOffset": len(base_bin), "byteLength": 8},
                ],
                "accessors": [
                    {
                        "bufferView": 0,
                        "componentType": 5126,
                        "count": 3,
                        "type": "VEC3",
                        "min": [0.0, 0.0, 0.0],
                        "max": [1.0, 1.0, 0.0],
                    },
                    {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
                ],
                "images": [{"bufferView": 2, "mimeType": "image/ktx2"}],
            }
            p_ktx = root / "ktx2.glb"
            p_ktx.write_bytes(build_glb_bytes(ktx_gltf, ktx_bin))

            apng_bytes = make_apng(root / "embed_apng.png", size=(8, 8)).read_bytes()
            p_embed_apng = build_minimal_valid_glb(root / "embed_apng.glb", embed_png_bytes=apng_bytes)

            for unsup_path in (p_sparse, p_draco, p_ktx, p_embed_apng):
                proc_i, data_i = run_cli("model", "inspect", str(unsup_path), "--json")
                self.assertNotEqual(proc_i.returncode, 0, f"{unsup_path.name} should exit non-zero")
                assert data_i is not None
                self.assertFalse(data_i["valid_structure"])
                self.assertEqual(data_i["structure_status"], "unsupported", f"{unsup_path.name}: {data_i}")
                self.assertEqual(data_i["art_approval_status"], "blocked_unsupported_glb")

                proc_r, data_r = run_cli(
                    "model", "register", "--workspace", str(ws),
                    "--task", "glb-2d", "--glb", str(unsup_path), "--json",
                )
                self.assertNotEqual(proc_r.returncode, 0)
                assert data_r is not None
                self.assertEqual(data_r["error_code"], "glb_unsupported")

            # --- C. No active mesh instance in active scene MUST NOT report valid ---
            for name, scene_patch in (
                ("no_nodes", {"scene": 0, "scenes": [{"nodes": []}], "nodes": []}),
                ("empty_node", {"scene": 0, "scenes": [{"nodes": [0]}], "nodes": [{"name": "Empty"}]}),
                ("mesh_in_inactive_scene", {"scene": 0, "scenes": [{"nodes": [0]}, {"nodes": [1]}], "nodes": [{"name": "Empty"}, {"mesh": 0}]}),
                ("missing_default_scene", {"scenes": [{"nodes": [0]}], "nodes": [{"mesh": 0}]}),
            ):
                gltf_no_inst = {
                    "asset": {"version": "2.0"},
                    "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
                    "buffers": [{"byteLength": len(base_bin)}],
                    "bufferViews": [
                        {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bin)},
                        {"buffer": 0, "byteOffset": len(pos_bin), "byteLength": 6},
                    ],
                    "accessors": [
                        {"bufferView": 0, "componentType": 5126, "count": 3, "type": "VEC3"},
                        {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
                    ],
                }
                gltf_no_inst.update(scene_patch)
                p_ni = root / f"{name}.glb"
                p_ni.write_bytes(build_glb_bytes(gltf_no_inst, base_bin))
                res_ni = inspect_glb(p_ni)
                self.assertFalse(res_ni.valid, f"{name} should fail")
                self.assertIn("no_active_mesh_instance", [e["code"] for e in res_ni.errors])

            # --- D. Wrong-type JSON fields MUST return structured error without TypeError ---
            malformed_gltfs = [
                {
                    "asset": {"version": "2.0"},
                    "scene": 0,
                    "scenes": [{"nodes": [0]}],
                    "nodes": [{"mesh": 0, "matrix": "bad"}],
                    "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
                    "buffers": [{"byteLength": len(pos_bin)}],
                    "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bin)}],
                    "accessors": [{"bufferView": 0, "componentType": [], "count": 3, "type": {}}],
                    "images": [{"bufferView": 0, "mimeType": ["image/png"]}],
                    "materials": "not_a_list",
                    "skins": 42,
                    "extensionsRequired": 123,
                    "extensionsUsed": [123],
                },
                {
                    "asset": {"version": "2.0"},
                    "scene": 0,
                    "scenes": [{"nodes": [0]}],
                    "nodes": [{"mesh": 0}],
                    "meshes": [{"primitives": [{"attributes": {"POSITION": 0}}]}],
                    "buffers": [{"byteLength": len(pos_bin)}],
                    "bufferViews": [{"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bin)}],
                    "accessors": [
                        {
                            "bufferView": 0,
                            "componentType": 5126,
                            "count": 3,
                            "type": "VEC3",
                            "sparse": {
                                "count": 1,
                                "indices": {"bufferView": [], "componentType": {}},
                                "values": {"bufferView": {}},
                            },
                        }
                    ],
                },
            ]
            for idx, mobj in enumerate(malformed_gltfs):
                pm = root / f"malformed_{idx}.glb"
                pm.write_bytes(build_glb_bytes(mobj, pos_bin))
                proc_m, data_m = run_cli("model", "inspect", str(pm), "--json")
                self.assertNotEqual(proc_m.returncode, 0)
                self.assertNotIn("Traceback", proc_m.stderr)
                assert data_m is not None
                self.assertFalse(data_m["valid_structure"])
                self.assertGreater(len(data_m["errors"]), 0)

            # --- E. Deep node chains (1500 nodes) MUST NOT cause RecursionError ---
            deep_count = 1500
            deep_nodes = [{"children": [i + 1]} for i in range(deep_count - 1)]
            deep_nodes.append({"mesh": 0})
            deep_gltf = {
                "asset": {"version": "2.0"},
                "scene": 0,
                "scenes": [{"nodes": [0]}],
                "nodes": deep_nodes,
                "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]}],
                "buffers": [{"byteLength": len(base_bin)}],
                "bufferViews": [
                    {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bin)},
                    {"buffer": 0, "byteOffset": len(pos_bin), "byteLength": 6},
                ],
                "accessors": [
                    {
                        "bufferView": 0,
                        "componentType": 5126,
                        "count": 3,
                        "type": "VEC3",
                        "min": [0.0, 0.0, 0.0],
                        "max": [1.0, 1.0, 0.0],
                    },
                    {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
                ],
            }
            p_deep_ok = root / "deep_1500.glb"
            p_deep_ok.write_bytes(build_glb_bytes(deep_gltf, base_bin))
            res_deep_ok = inspect_glb(p_deep_ok)
            self.assertTrue(res_deep_ok.valid, f"Deep valid chain failed: {res_deep_ok.errors}")
            assert res_deep_ok.summary is not None
            self.assertEqual(res_deep_ok.summary["active_mesh_instance_count"], 1)

            deep_nodes_cycle = [dict(n) for n in deep_nodes]
            deep_nodes_cycle[-1]["children"] = [0]
            deep_cycle_gltf = dict(deep_gltf, nodes=deep_nodes_cycle)
            p_deep_cyc = root / "deep_cycle_1500.glb"
            p_deep_cyc.write_bytes(build_glb_bytes(deep_cycle_gltf, base_bin))
            res_deep_cyc = inspect_glb(p_deep_cyc)
            self.assertFalse(res_deep_cyc.valid)
            self.assertIn("node_hierarchy_cycle", [e["code"] for e in res_deep_cyc.errors])

            # --- F. Abnormal embedded image (decompression bomb) returns structured error without crashing ---
            bomb_glb = build_minimal_valid_glb(
                root / "bomb_tex.glb",
                embed_png_bytes=make_png_decompression_bomb_bytes(),
            )
            proc_bomb, data_bomb = run_cli("model", "inspect", str(bomb_glb), "--json")
            self.assertNotEqual(proc_bomb.returncode, 0)
            self.assertNotIn("Traceback", proc_bomb.stderr)
            assert data_bomb is not None
            self.assertFalse(data_bomb["valid_structure"])
            self.assertIn(
                "embedded_image_decompression_bomb",
                [e["code"] for e in data_bomb["errors"]],
            )

            # --- G. CLI `--json` placement works at root, group, and leaf positions ---
            good_glb = build_minimal_valid_glb(root / "good_json_pos.glb")
            for argv in (
                ("model", "inspect", str(good_glb), "--json"),
                ("model", "inspect", "--json", str(good_glb)),
                ("model", "--json", "inspect", str(good_glb)),
                ("--json", "model", "inspect", str(good_glb)),
            ):
                p_j, d_j = run_cli(*argv)
                self.assertEqual(p_j.returncode, 0, f"argv={argv} stderr={p_j.stderr}")
                assert d_j is not None
                self.assertTrue(d_j["valid_structure"])

    def test_demo_simulated_signoff_rejected_as_real_3d_input_and_16bit_render_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            demo_dir = root / "demo_run"
            p_demo, d_demo = run_cli("demo", "--work", str(demo_dir), "--json")
            self.assertEqual(p_demo.returncode, 0, p_demo.stderr)
            assert d_demo is not None

            demo_ws = demo_dir / "workspace"
            glb = build_minimal_valid_glb(root / "mesh.glb")

            # Attempting to register a real 3D model using a demo-simulated 2D signoff MUST FAIL!
            p_mreg, d_mreg = run_cli(
                "model", "register", "--workspace", str(demo_ws),
                "--task", "demo-lantern-01", "--glb", str(glb), "--model-id", "mdl-from-demo", "--json",
            )
            self.assertNotEqual(p_mreg.returncode, 0)
            assert d_mreg is not None
            self.assertEqual(d_mreg["error_code"], "demo_signoff_cannot_gate_real_3d")

            # Direct call to reverify_approved_2d_concept also rejects signoff.is_demo_simulated!
            store = WorkspaceStore(demo_ws)
            with store.readonly() as conn:
                task_row = conn.execute("SELECT * FROM tasks WHERE task_id = 'demo-lantern-01'").fetchone()
                cand_row = conn.execute(
                    "SELECT * FROM candidates WHERE task_id = 'demo-lantern-01' AND is_active = 1"
                ).fetchone()
                with self.assertRaises(StateError) as ctx:
                    reverify_approved_2d_concept(store, conn, task_row, cand_row)
                self.assertEqual(ctx.exception.code, "demo_signoff_cannot_gate_real_3d")

            # Real approved 2D task + 3D model: verify 16-bit PNG render rejected & 3D --report strict scope/subject check.
            real_ws = root / "real_ws"
            _approve_2d_task(real_ws, root, "real-3d-t")
            p_ok, _ = run_cli(
                "model", "register", "--workspace", str(real_ws),
                "--task", "real-3d-t", "--glb", str(glb), "--model-id", "mdl-r3", "--json",
            )
            self.assertEqual(p_ok.returncode, 0)

            r16 = make_16bit_png(root / "render16.png", color_type=2, size=(16, 16))
            p_r16, d_r16 = run_cli(
                "model", "render-add", "--workspace", str(real_ws),
                "--task", "real-3d-t", "--model-id", "mdl-r3", "--view", "front",
                "--image", str(r16), "--json",
            )
            self.assertEqual(p_r16.returncode, 2)
            assert d_r16 is not None
            self.assertEqual(d_r16["error_code"], "unsupported_png_bit_depth")

            r8 = make_rgba_png(root / "render8.png", size=(16, 16), fill=(60, 80, 100, 255))

            # Mid-flight digest mismatch during add_model_render MUST fail and roll back cleanly.
            real_store = WorkspaceStore(real_ws)
            with mock.patch.object(
                real_store, "store_verified_bytes", return_value=("blobs/00/" + "0" * 64 + ".png", "0" * 64)
            ):
                with self.assertRaises(IntegrityError) as ctx_rm:
                    add_model_render(
                        real_store,
                        task_id="real-3d-t",
                        model_id="mdl-r3",
                        view_name="front",
                        image_path=r8,
                    )
                self.assertEqual(ctx_rm.exception.code, "source_file_changed")
            with real_store.readonly() as conn:
                self.assertEqual(
                    conn.execute("SELECT COUNT(*) FROM model_renders WHERE model_id = 'mdl-r3'").fetchone()[0],
                    0,
                )

            self.assertEqual(
                run_cli(
                    "model", "render-add", "--workspace", str(real_ws),
                    "--task", "real-3d-t", "--model-id", "mdl-r3", "--view", "front",
                    "--image", str(r8), "--json",
                )[0].returncode,
                0,
            )
            pkts_3d = root / "pkts_3d"
            self.assertEqual(
                run_cli(
                    "model", "render-export", "--workspace", str(real_ws),
                    "--task", "real-3d-t", "--model-id", "mdl-r3", "--view", "front",
                    "--out", str(pkts_3d), "--json",
                )[0].returncode,
                0,
            )
            tpl_3d = json.loads((pkts_3d / "seat_a" / "response_template.json").read_text(encoding="utf-8"))
            tpl_3d["verdict"] = "approve"
            tpl_3d["evidence"] = ["Rendered front silhouette is clean and sharp."]
            tpl_3d["summary"] = "OK"

            # 3D --report missing scope or empty subject_rgba_sha256 MUST fail.
            for bad_name, bad_payload, exp_code in (
                ("3d_empty_scope", dict(tpl_3d, scope=""), "missing_scope"),
                ("3d_null_subj", dict(tpl_3d, subject_rgba_sha256=None), "missing_subject_rgba_sha256"),
                ("3d_wrong_scope", dict(tpl_3d, scope="2d"), "scope_mismatch"),
            ):
                rf = root / f"{bad_name}.json"
                rf.write_text(json.dumps(bad_payload), encoding="utf-8")
                p_b, d_b = run_cli("model", "render-submit", "--workspace", str(real_ws), "--report", str(rf), "--json")
                self.assertNotEqual(p_b.returncode, 0)
                assert d_b is not None
                self.assertEqual(d_b["error_code"], exp_code)

            # 3D exported packet tampering on Seat B reference_01.png rejected; --reissue recovers Seat B without touching Seat A.
            rep_3d_a = root / "rep_3d_a.json"
            rep_3d_a.write_text(json.dumps(tpl_3d), encoding="utf-8")
            self.assertEqual(
                run_cli("model", "render-submit", "--workspace", str(real_ws), "--report", str(rep_3d_a), "--json")[0].returncode,
                0,
            )
            make_rgba_png(pkts_3d / "seat_b" / "reference_01.png", size=(32, 32), fill=(255, 0, 255, 255))
            tpl_3d_b = json.loads((pkts_3d / "seat_b" / "response_template.json").read_text(encoding="utf-8"))
            tpl_3d_b["verdict"] = "approve"
            tpl_3d_b["evidence"] = ["Matches approved 2D concept silhouette cleanly."]
            tpl_3d_b["summary"] = "OK B"
            rep_3d_b = root / "rep_3d_b.json"
            rep_3d_b.write_text(json.dumps(tpl_3d_b), encoding="utf-8")
            p_3d_tb, d_3d_tb = run_cli("model", "render-submit", "--workspace", str(real_ws), "--report", str(rep_3d_b), "--json")
            self.assertNotEqual(p_3d_tb.returncode, 0)
            self.assertNotIn(str(root), p_3d_tb.stdout)
            assert d_3d_tb is not None
            self.assertEqual(d_3d_tb["error_code"], "exported_packet_tampered")

            pkts_3d_re = root / "pkts_3d_reissue"
            p_3d_re, d_3d_re = run_cli(
                "model", "render-export", "--workspace", str(real_ws),
                "--task", "real-3d-t", "--model-id", "mdl-r3", "--view", "front",
                "--out", str(pkts_3d_re), "--reissue", "--json",
            )
            self.assertEqual(p_3d_re.returncode, 0, p_3d_re.stderr)
            assert d_3d_re is not None
            self.assertEqual(d_3d_re["exported_seats"], ["B"])
            self.assertEqual(d_3d_re["preserved_submitted_seats"], ["A"])
            tpl_3d_b2 = json.loads((pkts_3d_re / "seat_b" / "response_template.json").read_text(encoding="utf-8"))
            tpl_3d_b2["verdict"] = "approve"
            tpl_3d_b2["evidence"] = ["Reissued Seat B reference verified cleanly against front render."]
            tpl_3d_b2["summary"] = "OK B2"
            rep_3d_b2 = root / "rep_3d_b2.json"
            rep_3d_b2.write_text(json.dumps(tpl_3d_b2), encoding="utf-8")
            self.assertEqual(
                run_cli("model", "render-submit", "--workspace", str(real_ws), "--report", str(rep_3d_b2), "--json")[0].returncode,
                0,
            )
            p_3d_adj, d_3d_adj = run_cli(
                "model", "render-adjudicate", "--workspace", str(real_ws),
                "--task", "real-3d-t", "--model-id", "mdl-r3", "--view", "front", "--json",
            )
            self.assertEqual(p_3d_adj.returncode, 0)
            assert d_3d_adj is not None
            self.assertEqual(d_3d_adj["adjudication"]["outcome"], "approved_for_signoff")

            # Omitting `--confirm` on `model signoff` MUST fail with signoff_confirmation_required!
            p_ms_nc, d_ms_nc = run_cli(
                "model", "signoff", "--workspace", str(real_ws),
                "--task", "real-3d-t", "--model-id", "mdl-r3",
                "--signer", "author", "--ack-unverified", "--json",
            )
            self.assertEqual(p_ms_nc.returncode, 2)
            assert d_ms_nc is not None
            self.assertEqual(d_ms_nc["error_code"], "signoff_confirmation_required")

    def test_glb_alignment_minmax_texture_material_and_embedded_png_crc_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ws = root / "ws"
            _approve_2d_task(ws, root, "glb-r4")

            valid_png = make_rgba_png(root / "tex.png", size=(8, 8), fill=(120, 160, 200, 255))
            valid_png_bytes = valid_png.read_bytes()

            # 1. Valid textured GLB with proper alignment, POSITION min/max, sampler, texture source, and material passes!
            valid_tex_glb = build_minimal_valid_glb(
                root / "valid_textured.glb",
                embed_png_bytes=valid_png_bytes,
                include_material_texture=True,
            )
            p_ok, d_ok = run_cli("model", "inspect", str(valid_tex_glb), "--json")
            self.assertEqual(p_ok.returncode, 0, p_ok.stderr)
            assert d_ok is not None
            self.assertTrue(d_ok["valid_structure"])
            self.assertEqual(d_ok["structure_status"], "valid_structure")
            self.assertEqual(d_ok["art_approval_status"], "not_evaluated_requires_render_blind_review")
            self.assertEqual(d_ok["summary"]["material_count"], 1)
            self.assertEqual(d_ok["summary"]["texture_count"], 1)
            self.assertEqual(d_ok["summary"]["image_count"], 1)

            # Register succeeds cleanly.
            p_reg_ok, _ = run_cli(
                "model", "register", "--workspace", str(ws),
                "--task", "glb-r4", "--glb", str(valid_tex_glb), "--model-id", "mdl-ok-r4", "--json",
            )
            self.assertEqual(p_reg_ok.returncode, 0)

            # 2. Flipped IDAT CRC in render PNG rejected by `model render-add` too!
            bad_crc_png = root / "bad_render_crc.png"
            bad_crc_png.write_bytes(flip_png_chunk_crc_bit(valid_png_bytes, b"IDAT"))
            p_rcrc, d_rcrc = run_cli(
                "model", "render-add", "--workspace", str(ws),
                "--task", "glb-r4", "--model-id", "mdl-ok-r4", "--view", "front",
                "--image", str(bad_crc_png), "--json",
            )
            self.assertEqual(p_rcrc.returncode, 2)
            assert d_rcrc is not None
            self.assertEqual(d_rcrc["error_code"], "invalid_png_file")

            # Helper to create base valid GLB dict + bin for targeted single-defect mutations.
            pos_bin = b"".join(struct.pack("<3f", *v) for v in ((0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)))
            idx_bin = b"".join(struct.pack("<H", i) for i in (0, 1, 2)) + b"\x00\x00"
            base_bin = pos_bin + idx_bin + valid_png_bytes

            def _base_gltf(bin_len: int = len(base_bin)) -> dict:
                return {
                    "asset": {"version": "2.0"},
                    "scene": 0,
                    "scenes": [{"nodes": [0]}],
                    "nodes": [{"mesh": 0}],
                    "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1, "material": 0}]}],
                    "buffers": [{"byteLength": bin_len}],
                    "bufferViews": [
                        {"buffer": 0, "byteOffset": 0, "byteLength": len(pos_bin)},
                        {"buffer": 0, "byteOffset": len(pos_bin), "byteLength": 6},
                        {"buffer": 0, "byteOffset": len(pos_bin) + len(idx_bin), "byteLength": len(valid_png_bytes)},
                    ],
                    "accessors": [
                        {
                            "bufferView": 0,
                            "componentType": 5126,
                            "count": 3,
                            "type": "VEC3",
                            "min": [0.0, 0.0, 0.0],
                            "max": [1.0, 1.0, 0.0],
                        },
                        {"bufferView": 1, "componentType": 5123, "count": 3, "type": "SCALAR"},
                    ],
                    "images": [{"bufferView": 2, "mimeType": "image/png"}],
                    "samplers": [{"magFilter": 9729, "minFilter": 9987, "wrapS": 10497, "wrapT": 10497}],
                    "textures": [{"sampler": 0, "source": 0}],
                    "materials": [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 0}}}],
                }

            bad_cases: list[tuple[str, bytes, str]] = []

            # A. Embedded PNG with flipped IDAT CRC bit, trailing garbage after IEND, and corrupt zlib payload with valid CRC.
            bad_crc_glb = build_minimal_valid_glb(
                root / "embed_bad_crc.glb",
                embed_png_bytes=flip_png_chunk_crc_bit(valid_png_bytes, b"IDAT"),
                include_material_texture=True,
            )
            bad_cases.append(("embed_idat_crc.glb", bad_crc_glb.read_bytes(), "corrupted_embedded_image"))

            bad_trail_glb = build_minimal_valid_glb(
                root / "embed_trailing.glb",
                embed_png_bytes=valid_png_bytes + b"JUNK",
                include_material_texture=True,
            )
            bad_cases.append(("embed_trailing.glb", bad_trail_glb.read_bytes(), "corrupted_embedded_image"))

            # Corrupt zlib data inside IDAT while keeping valid chunk CRCs (proves real pixel decode!).
            corrupt_zlib_out = bytearray(b"\x89PNG\r\n\x1a\n")
            off = 8
            while off < len(valid_png_bytes):
                clen = struct.unpack_from(">I", valid_png_bytes, off)[0]
                ctype = valid_png_bytes[off + 4 : off + 8]
                cdata = bytearray(valid_png_bytes[off + 8 : off + 8 + clen])
                if ctype == b"IDAT" and cdata:
                    cdata[len(cdata) // 2] ^= 0xFF
                corrupt_zlib_out += struct.pack(">I", len(cdata)) + ctype + bytes(cdata)
                corrupt_zlib_out += struct.pack(">I", zlib.crc32(ctype + bytes(cdata)) & 0xFFFFFFFF)
                off += 12 + clen
            bad_zlib_glb = build_minimal_valid_glb(
                root / "embed_bad_zlib.glb",
                embed_png_bytes=bytes(corrupt_zlib_out),
                include_material_texture=True,
            )
            bad_cases.append(("embed_bad_zlib.glb", bad_zlib_glb.read_bytes(), "corrupted_embedded_image"))

            # B. Unaligned POSITION bufferView.byteOffset = 2 (not 4-byte aligned).
            unaligned_bin = b"\x00\x00" + pos_bin + b"\x00\x00" + idx_bin + valid_png_bytes
            g_unaligned_bv = _base_gltf(len(unaligned_bin))
            g_unaligned_bv["bufferViews"][0] = {"buffer": 0, "byteOffset": 2, "byteLength": len(pos_bin)}
            g_unaligned_bv["bufferViews"][1] = {"buffer": 0, "byteOffset": 40, "byteLength": 6}
            g_unaligned_bv["bufferViews"][2] = {"buffer": 0, "byteOffset": 48, "byteLength": len(valid_png_bytes)}
            bad_cases.append(("unaligned_pos_bv.glb", build_glb_bytes(g_unaligned_bv, unaligned_bin), "accessor_unaligned_offset"))

            # C. Unaligned POSITION accessor.byteOffset = 2.
            g_unaligned_acc = _base_gltf(len(unaligned_bin))
            g_unaligned_acc["bufferViews"][0] = {"buffer": 0, "byteOffset": 0, "byteLength": 2 + len(pos_bin)}
            g_unaligned_acc["accessors"][0]["byteOffset"] = 2
            g_unaligned_acc["bufferViews"][1] = {"buffer": 0, "byteOffset": 40, "byteLength": 6}
            g_unaligned_acc["bufferViews"][2] = {"buffer": 0, "byteOffset": 48, "byteLength": len(valid_png_bytes)}
            bad_cases.append(("unaligned_pos_acc.glb", build_glb_bytes(g_unaligned_acc, unaligned_bin), "accessor_unaligned_offset"))

            # D. Unaligned UNSIGNED_SHORT indices at odd byte offset (37).
            odd_idx_bin = pos_bin + b"\x00" + idx_bin + valid_png_bytes
            g_odd_idx = _base_gltf(len(odd_idx_bin))
            g_odd_idx["bufferViews"][1] = {"buffer": 0, "byteOffset": len(pos_bin) + 1, "byteLength": 6}
            g_odd_idx["bufferViews"][2] = {"buffer": 0, "byteOffset": len(pos_bin) + 1 + len(idx_bin), "byteLength": len(valid_png_bytes)}
            bad_cases.append(("unaligned_indices.glb", build_glb_bytes(g_odd_idx, odd_idx_bin), "accessor_unaligned_offset"))

            # E. Unaligned vertex attribute stride (TEXCOORD_0 VEC2 UNSIGNED_BYTE, tightly packed stride=2 != multiple of 4).
            uv_bin = base_bin + b"\x00\x01\x02\x03\x04\x05\x00\x00"
            g_uv_unaligned = _base_gltf(len(uv_bin))
            g_uv_unaligned["bufferViews"].append({"buffer": 0, "byteOffset": len(base_bin), "byteLength": 6})
            g_uv_unaligned["accessors"].append({"bufferView": 3, "componentType": 5121, "count": 3, "type": "VEC2"})
            g_uv_unaligned["meshes"][0]["primitives"][0]["attributes"]["TEXCOORD_0"] = 2
            bad_cases.append(("unaligned_attr_stride.glb", build_glb_bytes(g_uv_unaligned, uv_bin), "vertex_attribute_unaligned"))

            # F. Indices bufferView with forbidden byteStride.
            g_idx_stride = _base_gltf()
            g_idx_stride["bufferViews"][1]["byteStride"] = 4
            g_idx_stride["bufferViews"][1]["byteLength"] = 12
            idx_stride_bin = pos_bin + (b"\x00\x00\x00\x00" * 3) + valid_png_bytes
            g_idx_stride["buffers"][0]["byteLength"] = len(idx_stride_bin)
            g_idx_stride["bufferViews"][2]["byteOffset"] = len(pos_bin) + 12
            bad_cases.append(("indices_stride.glb", build_glb_bytes(g_idx_stride, idx_stride_bin), "indices_byte_stride_forbidden"))

            # G. Missing POSITION min/max declaration.
            g_no_minmax = _base_gltf()
            del g_no_minmax["accessors"][0]["min"]
            del g_no_minmax["accessors"][0]["max"]
            bad_cases.append(("pos_missing_minmax.glb", build_glb_bytes(g_no_minmax, base_bin), "position_missing_min_max"))

            # H. POSITION min > max.
            g_min_gt_max = _base_gltf()
            g_min_gt_max["accessors"][0]["min"] = [2.0, 0.0, 0.0]
            g_min_gt_max["accessors"][0]["max"] = [1.0, 1.0, 0.0]
            bad_cases.append(("pos_min_gt_max.glb", build_glb_bytes(g_min_gt_max, base_bin), "accessor_min_exceeds_max"))

            # I. POSITION actual vertex exceeds declared max (declared max.x=0.5 while vertex at x=1.0).
            g_exceed_max = _base_gltf()
            g_exceed_max["accessors"][0]["max"] = [0.5, 1.0, 0.0]
            bad_cases.append(("pos_exceeds_max.glb", build_glb_bytes(g_exceed_max, base_bin), "position_bounds_mismatch"))

            # J. POSITION declared bounds looser than actual vertices (max=[5,5,5] while vertices in [0..1]).
            g_loose_max = _base_gltf()
            g_loose_max["accessors"][0]["max"] = [5.0, 5.0, 5.0]
            bad_cases.append(("pos_loose_max.glb", build_glb_bytes(g_loose_max, base_bin), "position_bounds_mismatch"))

            # K. Texture missing source image (不能缺图!).
            g_tex_no_src = _base_gltf()
            g_tex_no_src["textures"] = [{"sampler": 0}]
            bad_cases.append(("tex_missing_source.glb", build_glb_bytes(g_tex_no_src, base_bin), "texture_missing_source"))

            # L. Texture source index out of range.
            g_tex_bad_src = _base_gltf()
            g_tex_bad_src["textures"] = [{"sampler": 0, "source": 9}]
            bad_cases.append(("tex_bad_source.glb", build_glb_bytes(g_tex_bad_src, base_bin), "texture_bad_source"))

            # M. Texture sampler index out of range.
            g_tex_bad_samp = _base_gltf()
            g_tex_bad_samp["textures"] = [{"sampler": 5, "source": 0}]
            bad_cases.append(("tex_bad_sampler.glb", build_glb_bytes(g_tex_bad_samp, base_bin), "texture_bad_sampler"))

            # N. Invalid sampler filter enum.
            g_bad_filter = _base_gltf()
            g_bad_filter["samplers"] = [{"magFilter": 12345}]
            bad_cases.append(("bad_sampler_filter.glb", build_glb_bytes(g_bad_filter, base_bin), "invalid_sampler_filter"))

            # O. Material baseColorTexture index out of range.
            g_mat_bad_tex = _base_gltf()
            g_mat_bad_tex["materials"] = [{"pbrMetallicRoughness": {"baseColorTexture": {"index": 7}}}]
            bad_cases.append(("mat_bad_tex_idx.glb", build_glb_bytes(g_mat_bad_tex, base_bin), "material_bad_texture_index"))

            # P. Material normalTexture pointing to a texture with missing image source.
            g_mat_missing_img = _base_gltf()
            g_mat_missing_img["textures"] = [{"sampler": 0}]
            g_mat_missing_img["materials"] = [{"normalTexture": {"index": 0}}]
            bad_cases.append(("mat_missing_img.glb", build_glb_bytes(g_mat_missing_img, base_bin), "material_texture_missing_image"))

            # Q. GLB JSON chunk with duplicate key.
            dup_json_raw = b'{"asset":{"version":"2.0","version":"2.0"}}'
            dup_pad = (4 - (len(dup_json_raw) % 4)) % 4
            dup_chunk = dup_json_raw + (b" " * dup_pad)
            dup_glb = struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(dup_chunk)) + struct.pack("<II", len(dup_chunk), 0x4E4F534A) + dup_chunk
            bad_cases.append(("dup_json_key.glb", dup_glb, "invalid_json_chunk"))

            for fname, blob, expected_code in bad_cases:
                p = root / fname
                p.write_bytes(blob)
                res = inspect_glb(p)
                self.assertFalse(res.valid, f"{fname} MUST NOT report valid_structure")
                self.assertEqual(res.structure_status, "corrupted", f"{fname}: {res.errors}")
                codes = [e["code"] for e in res.errors]
                self.assertIn(expected_code, codes, f"{fname} expected {expected_code}, got {codes}")

                # Cannot register via CLI either!
                p_reg, d_reg = run_cli(
                    "model", "register", "--workspace", str(ws),
                    "--task", "glb-r4", "--glb", str(p), "--json",
                )
                self.assertNotEqual(p_reg.returncode, 0, f"{fname} must not register")
                assert d_reg is not None
                self.assertEqual(d_reg["error_code"], "glb_corrupted", f"{fname}: {d_reg}")


if __name__ == "__main__":
    unittest.main()
