"""End-to-end tests for `python -m sfart demo --work <dir>`."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from sfart.demo import LANTERN_EDIT_RECT
from sfart.imaging import compare_protected_region, inspect_png
from tests.helpers import RELEASE_ROOT, clean_subprocess_env, read_png_chunk_types, run_cli


class DemoCliTests(unittest.TestCase):
    def test_demo_full_lifecycle_in_new_and_empty_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Run in a brand-new (non-existent) directory.
            demo_dir = Path(tmp) / "lantern_demo_new"
            proc1, data1 = run_cli("demo", "--work", str(demo_dir), "--json")
            self.assertEqual(proc1.returncode, 0, proc1.stderr)
            self.assertIsNotNone(data1)
            assert data1 is not None
            self.assertTrue(data1["ok"])
            self.assertEqual(data1["isolation_claim"], "material_separation_only")
            self.assertIn("SIMULATED", data1["demo_notice"])
            self.assertIn("NEVER auto-vote", data1["demo_notice"])

            # Verify no cleanup marker file is written.
            self.assertFalse((demo_dir / ".sfart-demo-marker.json").exists())

            # Verify all required outputs exist and are valid PNGs/docs.
            baseline = demo_dir / "01_baseline_lantern.png"
            bad = demo_dir / "02_bad_candidate_lantern.png"
            revised = demo_dir / "03_revised_lantern.png"
            comparison = demo_dir / "04_comparison.png"
            final_png = demo_dir / "delivery" / "final_asset.png"
            manifest_path = demo_dir / "delivery" / "manifest.json"
            report_path = demo_dir / "demo_report.md"

            for path in (baseline, bad, revised, comparison, final_png, manifest_path, report_path):
                self.assertTrue(path.is_file(), f"Missing demo output: {path.name}")

            # Verify bad edit actually violated protected region while revised restored it to 0.
            bad_rep, _ = compare_protected_region(baseline, bad, LANTERN_EDIT_RECT)
            self.assertGreater(bad_rep.protected_changed_pixels, 0)
            self.assertGreater(bad_rep.inside_changed_pixels, 0)

            rev_rep, _ = compare_protected_region(baseline, revised, LANTERN_EDIT_RECT)
            self.assertEqual(rev_rep.protected_changed_pixels, 0)
            self.assertEqual(rev_rep.inside_changed_pixels, bad_rep.inside_changed_pixels)

            # Final delivered asset has exact revised RGBA pixels and stripped PNG chunks.
            self.assertEqual(
                inspect_png(revised).rgba_sha256,
                inspect_png(final_png).rgba_sha256,
            )
            self.assertLessEqual(set(read_png_chunk_types(final_png)), {b"IHDR", b"IDAT", b"IEND"})

            # Report explicitly states demo uses simulated opinions and never auto-votes in production.
            report_text = report_path.read_text(encoding="utf-8")
            self.assertIn("模拟", report_text)
            self.assertIn("自动投票", report_text)
            self.assertNotIn(str(demo_dir), report_text)  # No leaked absolute paths.

            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            self.assertEqual(manifest["protected_region_check"]["outside_changed_pixels"], 0)
            self.assertTrue(manifest["signoff"]["demo_simulated"])
            self.assertNotIn(str(demo_dir), json.dumps(manifest))

            # Clean delivery directory contains ONLY final_asset.png and manifest.json.
            self.assertEqual(
                sorted(p.name for p in (demo_dir / "delivery").iterdir()),
                ["final_asset.png", "manifest.json"],
            )

            # 2. Run in an existing completely empty directory succeeds cleanly.
            empty_dir = Path(tmp) / "lantern_demo_empty"
            empty_dir.mkdir()
            proc2, data2 = run_cli("demo", "--work", str(empty_dir), "--json")
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertIsNotNone(data2)
            assert data2 is not None
            self.assertTrue(data2["ok"])

    def test_demo_never_deletes_or_reuses_any_non_empty_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # Case 1: Fresh non-empty directory belonging to someone else.
            other_dir = root / "someone_else"
            other_dir.mkdir()
            precious = other_dir / "notes.txt"
            precious.write_text("do not overwrite me\n", encoding="utf-8")

            proc, data = run_cli("demo", "--work", str(other_dir), "--json")
            self.assertNotEqual(proc.returncode, 0)
            assert data is not None
            self.assertEqual(data["error_code"], "demo_dir_not_empty")
            self.assertEqual(precious.read_text(encoding="utf-8"), "do not overwrite me\n")

            # Case 2: Existing demo directory with personal files placed inside workspace/ & delivery/.
            demo_dir = root / "prior_demo"
            ok_proc, _ = run_cli("demo", "--work", str(demo_dir), "--json")
            self.assertEqual(ok_proc.returncode, 0)

            ws_private = demo_dir / "workspace" / "personal_notes.txt"
            ws_private.write_text("keep workspace personal item\n", encoding="utf-8")
            dlv_private = demo_dir / "delivery" / "personal_receipt.txt"
            dlv_private.write_text("keep delivery personal item\n", encoding="utf-8")

            rerun_proc, rerun_data = run_cli("demo", "--work", str(demo_dir), "--json")
            self.assertNotEqual(rerun_proc.returncode, 0)
            assert rerun_data is not None
            self.assertEqual(rerun_data["error_code"], "demo_dir_not_empty")
            self.assertEqual(ws_private.read_text(encoding="utf-8"), "keep workspace personal item\n")
            self.assertEqual(dlv_private.read_text(encoding="utf-8"), "keep delivery personal item\n")

            # Case 3: Directory with a forged/valid-looking .sfart-demo-marker.json MUST STILL be refused!
            forged_dir = root / "forged_marker_dir"
            (forged_dir / "workspace").mkdir(parents=True)
            (forged_dir / "delivery").mkdir(parents=True)
            (forged_dir / ".sfart-demo-marker.json").write_text(
                json.dumps(
                    {
                        "tool": "soloforge-art-automation",
                        "kind": "demo",
                        "version": "0.1.0",
                        "managed_entries": ["workspace", "delivery"],
                    }
                ),
                encoding="utf-8",
            )
            hidden_keep = forged_dir / "workspace" / "secret_keep.txt"
            hidden_keep.write_text("never delete via forged marker\n", encoding="utf-8")

            forged_proc, forged_data = run_cli("demo", "--work", str(forged_dir), "--json")
            self.assertNotEqual(forged_proc.returncode, 0)
            assert forged_data is not None
            self.assertEqual(forged_data["error_code"], "demo_dir_not_empty")
            self.assertEqual(hidden_keep.read_text(encoding="utf-8"), "never delete via forged marker\n")

            # Case 4: Regular file passed as --work is rejected without touching it.
            file_path = root / "not_a_dir.txt"
            file_path.write_text("plain file\n", encoding="utf-8")
            file_proc, file_data = run_cli("demo", "--work", str(file_path), "--json")
            self.assertNotEqual(file_proc.returncode, 0)
            assert file_data is not None
            self.assertEqual(file_data["error_code"], "demo_work_not_dir")
            self.assertEqual(file_path.read_text(encoding="utf-8"), "plain file\n")

    def test_demo_concurrent_empty_dir_race_and_symlink_refusal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Symlink pointing to an empty directory and dangling symlink MUST be refused.
            real_empty = root / "real_empty"
            real_empty.mkdir()
            sym_empty = root / "sym_empty"
            sym_empty.symlink_to(real_empty)
            p_sym, d_sym = run_cli("demo", "--work", str(sym_empty), "--json")
            self.assertNotEqual(p_sym.returncode, 0)
            assert d_sym is not None
            self.assertEqual(d_sym["error_code"], "demo_work_is_symlink")
            self.assertEqual(list(real_empty.iterdir()), [])

            dangling = root / "dangling_demo_link"
            dangling.symlink_to(root / "never_create_me")
            p_dang, d_dang = run_cli("demo", "--work", str(dangling), "--json")
            self.assertNotEqual(p_dang.returncode, 0)
            assert d_dang is not None
            self.assertEqual(d_dang["error_code"], "demo_work_is_symlink")
            self.assertFalse((root / "never_create_me").exists())

            # 2. Two processes racing `sfart demo --work <same_empty_dir>` -> at most one succeeds!
            shared_demo = root / "concurrent_demo_empty"
            shared_demo.mkdir()
            cmd = [sys.executable, "-m", "sfart", "demo", "--work", str(shared_demo), "--json"]
            env = clean_subprocess_env()
            p1 = subprocess.Popen(cmd, cwd=str(RELEASE_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            p2 = subprocess.Popen(cmd, cwd=str(RELEASE_ROOT), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            out1, err1 = p1.communicate(timeout=30)
            out2, err2 = p2.communicate(timeout=30)

            rcs = [p1.returncode, p2.returncode]
            self.assertEqual(rcs.count(0), 1, f"Expected exactly 1 demo winner, got rcs={rcs}, out1={out1}, out2={out2}, err1={err1}, err2={err2}")
            loser_out = out2 if p1.returncode == 0 else out1
            loser_data = json.loads(loser_out.strip())
            self.assertIn(loser_data["error_code"], ("demo_dir_busy", "demo_dir_not_empty"))

            # Winner's outputs are completely intact and valid.
            self.assertTrue((shared_demo / "demo_report.md").is_file())
            self.assertTrue((shared_demo / "delivery" / "final_asset.png").is_file())
            self.assertEqual(
                sorted(p.name for p in (shared_demo / "delivery").iterdir()),
                ["final_asset.png", "manifest.json"],
            )
            inspect_png(shared_demo / "delivery" / "final_asset.png")


if __name__ == "__main__":
    unittest.main()
