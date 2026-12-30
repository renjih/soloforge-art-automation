"""Self-contained fictional lantern demo exercising the full 2D workflow.

IMPORTANT:
Only this demo module generates simulated review opinions to demonstrate the
lifecycle end-to-end without API keys. Production CLI commands NEVER auto-vote.
"""

from __future__ import annotations

import io
import json
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from sfart import ISOLATION_CLAIM
from sfart.db import WorkspaceStore
from sfart.fs import ExclusiveEmptyDirClaim
from sfart.imaging import EditRect, compare_protected_region, load_rgba_png
from sfart.workflow import (
    adjudicate_task,
    create_task,
    deliver_task,
    export_task_review_packets,
    register_candidate,
    restore_task_candidate,
    signoff_task,
    submit_2d_review,
)

LANTERN_SIZE = (256, 256)
LANTERN_EDIT_RECT = EditRect(x=64, y=8, w=128, h=64)


def _encode_png_bytes(img: Image.Image) -> bytes:
    clean = Image.frombytes("RGBA", img.size, img.convert("RGBA").tobytes())
    buf = io.BytesIO()
    clean.save(buf, format="PNG")
    return buf.getvalue()


def _draw_lantern_image(*, enlarged_handle: bool, include_emblem: bool) -> Image.Image:
    """Synthesize a crisp 256x256 RGBA fictional lantern PNG using Pillow only."""
    img = Image.new("RGBA", LANTERN_SIZE, (22, 26, 38, 255))
    draw = ImageDraw.Draw(img)

    # Subtle ambient glow behind the lantern (entirely below y=72 so edit_rect stays clean).
    draw.ellipse((42, 78, 214, 224), fill=(36, 34, 44, 255))
    draw.ellipse((56, 86, 200, 212), fill=(52, 43, 46, 255))

    # --- Top Handle (strictly inside LANTERN_EDIT_RECT: x=64..192, y=8..72) ---
    if enlarged_handle:
        # Enlarged bold brass arch handle with mounts.
        draw.arc((78, 16, 178, 114), start=180, end=360, fill=(120, 84, 30, 255), width=12)
        draw.arc((80, 18, 176, 112), start=180, end=360, fill=(224, 178, 86, 255), width=8)
        draw.arc((83, 20, 173, 110), start=195, end=345, fill=(250, 222, 146, 255), width=2)
        draw.rectangle((78, 62, 92, 71), fill=(196, 148, 62, 255), outline=(92, 62, 22, 255))
        draw.rectangle((164, 62, 178, 71), fill=(196, 148, 62, 255), outline=(92, 62, 22, 255))
    else:
        # Baseline narrow small handle loop.
        draw.arc((106, 40, 150, 96), start=180, end=360, fill=(116, 82, 30, 255), width=8)
        draw.arc((108, 42, 148, 94), start=180, end=360, fill=(214, 168, 78, 255), width=4)
        draw.rectangle((106, 65, 114, 71), fill=(186, 142, 58, 255))
        draw.rectangle((142, 65, 150, 71), fill=(186, 142, 58, 255))

    # --- Protected Region: Lantern Cap, Glass Shade, Emblem, Base, Tassel (y >= 74) ---
    # Brass top cap.
    draw.rounded_rectangle(
        (84, 74, 172, 92), radius=5, fill=(188, 142, 58, 255), outline=(88, 58, 20, 255), width=2
    )
    draw.line((90, 78, 166, 78), fill=(242, 208, 128, 255), width=2)

    # Amber glass shade body.
    draw.rounded_rectangle(
        (74, 92, 182, 198), radius=14, fill=(232, 162, 48, 255), outline=(88, 54, 18, 255), width=3
    )
    # Warm inner glow panels.
    draw.rounded_rectangle((84, 100, 172, 190), radius=10, fill=(248, 196, 86, 255))
    draw.rounded_rectangle((96, 108, 160, 182), radius=8, fill=(254, 224, 132, 255))
    # Vertical structural bronze ribs.
    draw.line((96, 94, 96, 196), fill=(122, 78, 28, 255), width=3)
    draw.line((160, 94, 160, 196), fill=(122, 78, 28, 255), width=3)

    # Lampshade emblem ("灯罩标记") — crisp crimson & ivory 4-point crest.
    if include_emblem:
        cx, cy = 128, 145
        diamond = [(cx, cy - 22), (cx + 18, cy), (cx, cy + 22), (cx - 18, cy)]
        draw.polygon(diamond, fill=(158, 34, 34, 255), outline=(74, 18, 18, 255))
        inner_star = [(cx, cy - 13), (cx + 10, cy), (cx, cy + 13), (cx - 10, cy)]
        draw.polygon(inner_star, fill=(255, 244, 214, 255))
        draw.ellipse((cx - 4, cy - 4, cx + 4, cy + 4), fill=(184, 42, 36, 255))

    # Brass bottom base.
    draw.rounded_rectangle(
        (86, 198, 170, 215), radius=4, fill=(184, 138, 56, 255), outline=(88, 58, 20, 255), width=2
    )
    draw.line((92, 202, 164, 202), fill=(238, 204, 122, 255), width=2)

    # Bottom decorative tassel.
    draw.rectangle((124, 215, 132, 223), fill=(166, 36, 34, 255))
    draw.polygon([(123, 223), (133, 223), (137, 242), (119, 242)], fill=(192, 46, 40, 255))
    draw.line((128, 224, 128, 241), fill=(244, 196, 86, 255), width=2)

    return img


def _draw_rect_outline(draw: ImageDraw.ImageDraw, rect: EditRect, color: tuple[int, int, int, int]) -> None:
    x0, y0, x1, y1 = rect.box
    draw.rectangle((x0, y0, x1 - 1, y1 - 1), outline=color, width=2)


def _build_comparison_sheet_bytes(
    *,
    baseline_path: Path,
    bad_path: Path,
    revised_path: Path,
    final_path: Path,
    outside_diff_mask: Image.Image,
    bad_outside_px: int,
    revised_outside_px: int,
    revised_inside_px: int,
) -> bytes:
    """Create a 4-panel before/after comparison PNG highlighting the protected-region recovery."""
    base_img = load_rgba_png(baseline_path)
    bad_img = load_rgba_png(bad_path)
    rev_img = load_rgba_png(revised_path)
    fin_img = load_rgba_png(final_path)

    # Panel 1: baseline with editable-rect outline.
    p1 = base_img.copy()
    _draw_rect_outline(ImageDraw.Draw(p1), LANTERN_EDIT_RECT, (64, 216, 240, 255))

    # Panel 2: bad candidate with editable-rect outline + red overlay on protected-region violations.
    p2 = bad_img.copy()
    red_overlay = Image.new("RGBA", LANTERN_SIZE, (255, 48, 48, 175))
    # Binary highlight mask where outside_diff_mask > 0.
    violation_mask = outside_diff_mask.point(lambda v: 180 if v > 0 else 0)
    p2 = Image.composite(red_overlay, p2, violation_mask)
    p2_draw = ImageDraw.Draw(p2)
    _draw_rect_outline(p2_draw, LANTERN_EDIT_RECT, (64, 216, 240, 255))
    bbox = outside_diff_mask.getbbox()
    if bbox is not None:
        p2_draw.rectangle(
            (max(0, bbox[0] - 4), max(0, bbox[1] - 4), min(255, bbox[2] + 3), min(255, bbox[3] + 3)),
            outline=(255, 80, 80, 255),
            width=2,
        )

    # Panel 3: restored & revised candidate.
    p3 = rev_img.copy()
    _draw_rect_outline(ImageDraw.Draw(p3), LANTERN_EDIT_RECT, (88, 224, 128, 255))

    # Panel 4: clean delivered final asset (no overlays).
    p4 = fin_img.copy()

    pad = 18
    header_h = 44
    footer_h = 44
    panel_w, panel_h = LANTERN_SIZE
    total_w = pad * 5 + panel_w * 4
    total_h = header_h + panel_h + footer_h + pad

    sheet = Image.new("RGBA", (total_w, total_h), (15, 18, 26, 255))
    draw = ImageDraw.Draw(sheet)
    font = ImageFont.load_default()

    draw.rectangle((0, 0, total_w, header_h - 4), fill=(26, 32, 46, 255))
    draw.text(
        (pad, 14),
        "SOLOFORGE ART DEMO | SIMULATED OPINIONS ONLY (PRODUCTION CLI NEVER AUTO-VOTES) | CYAN=EDIT RECT  RED=PROTECTED VIOLATION",
        fill=(235, 240, 248, 255),
        font=font,
    )

    panels = [
        (p1, "1. BASELINE", "Small handle + emblem intact", (180, 218, 248, 255)),
        (p2, "2. BAD EDIT (ROUND 1)", f"Erased emblem! Outside: {bad_outside_px} px", (255, 120, 120, 255)),
        (p3, "3. RESTORED (ROUND 2)", f"Handle +{revised_inside_px} px | Outside: {revised_outside_px} px", (128, 236, 152, 255)),
        (p4, "4. CLEAN FINAL DELIVERY", "Dual re-reviewed + signed off (DEMO)", (246, 214, 124, 255)),
    ]

    for idx, (panel_img, title, subtitle, accent) in enumerate(panels):
        px = pad + idx * (panel_w + pad)
        py = header_h
        draw.rectangle(
            (px - 2, py - 2, px + panel_w + 1, py + panel_h + 1),
            outline=accent,
            width=2,
        )
        sheet.paste(panel_img, (px, py))
        draw.text((px, py + panel_h + 8), title, fill=accent, font=font)
        draw.text((px, py + panel_h + 24), subtitle, fill=(214, 220, 232, 255), font=font)

    return _encode_png_bytes(sheet)


def run_demo(work_dir: Path) -> dict[str, Any]:
    """Execute the full fictional lantern demo inside a new or empty directory.

    Exclusively locks `work_dir` for the full run so concurrent demo invocations
    cannot race, overwrite files, follow symlinks, or delete external files.
    """
    with ExclusiveEmptyDirClaim(
        work_dir,
        label="demo directory",
        not_dir_code="demo_work_not_dir",
        not_empty_code="demo_dir_not_empty",
        busy_code="demo_dir_busy",
        symlink_code="demo_work_is_symlink",
    ) as claim:
        claim.verify_still_empty()

        baseline_path = work_dir / "01_baseline_lantern.png"
        bad_path = work_dir / "02_bad_candidate_lantern.png"
        revised_path = work_dir / "03_revised_lantern.png"
        packets_r1_dir = work_dir / "packets_round_1"
        packets_r2_dir = work_dir / "packets_round_2"
        delivery_dir = work_dir / "delivery"

        # 1. Generate fictional baseline and flawed first edit exclusively inside locked work_dir.
        claim.write_bytes_exclusive(
            "01_baseline_lantern.png",
            _encode_png_bytes(_draw_lantern_image(enlarged_handle=False, include_emblem=True)),
        )
        claim.write_bytes_exclusive(
            "02_bad_candidate_lantern.png",
            _encode_png_bytes(_draw_lantern_image(enlarged_handle=True, include_emblem=False)),
        )

        workspace_dir = claim.create_subdir("workspace")
        store = WorkspaceStore(workspace_dir)

        # 2. Create task using real workflow engine.
        task_info = create_task(
            store,
            task_id="demo-lantern-01",
            goal="Enlarge the fictional lantern top brass handle inside edit_rect while preserving the lampshade emblem.",
            max_reworks=3,
            baseline_path=baseline_path,
            edit_rect=LANTERN_EDIT_RECT,
            reference_paths=[baseline_path],
            requirements=[
                "Top brass handle should be visibly larger and sturdier for silhouette readability.",
                "Lampshade crimson diamond emblem and body outside the top handle zone must remain intact.",
            ],
            neutral_questions=[
                "Is the lantern top handle clear and well-proportioned?",
                "Are the lampshade focal details crisp and free of unintentional blank spots?",
                "Provide concrete visual observations supporting your verdict.",
            ],
        )
        task_id = task_info["task_id"]

        # 3. Round 1: register bad candidate, export A/B packets, submit DEMO SIMULATED opinions, adjudicate -> REJECT.
        cand1 = register_candidate(
            store,
            task_id=task_id,
            image_path=bad_path,
            note="Demo round 1: enlarged handle, accidentally erased lampshade emblem.",
        )
        bad_report, outside_diff_mask = compare_protected_region(
            baseline_path, bad_path, LANTERN_EDIT_RECT
        )

        pkts1 = export_task_review_packets(store, task_id=task_id, out_dir=packets_r1_dir)
        submit_2d_review(
            store,
            task_id=task_id,
            seat="A",
            receipt_code=pkts1["seats"]["A"]["receipt_code"],
            packet_sha256=pkts1["seats"]["A"]["packet_sha256"],
            subject_rgba_sha256=pkts1["seats"]["A"]["subject_rgba_sha256"],
            verdict="uncertain",
            evidence=[
                "[DEMO SIMULATED] Top brass arch handle reads boldly and cleanly.",
                "[DEMO SIMULATED] Center of amber lampshade looks unusually blank without a focal mark.",
            ],
            summary="[DEMO SIMULATED] Handle looks sturdy, but center shade appears unexpectedly empty.",
            issues=["Center shade lacks focal detail"],
            reviewer_label="demo-sim-seat-a",
            is_demo_simulated=True,
        )
        submit_2d_review(
            store,
            task_id=task_id,
            seat="B",
            receipt_code=pkts1["seats"]["B"]["receipt_code"],
            packet_sha256=pkts1["seats"]["B"]["packet_sha256"],
            subject_rgba_sha256=pkts1["seats"]["B"]["subject_rgba_sha256"],
            verdict="reject",
            evidence=[
                "[DEMO SIMULATED] Top handle enlargement meets the silhouette requirement.",
                "[DEMO SIMULATED] Comparing against reference_01.png, the crimson diamond lampshade emblem was erased.",
            ],
            summary="[DEMO SIMULATED] Reject: lampshade emblem outside handle area was deleted.",
            issues=["Lampshade emblem missing outside editable area"],
            reviewer_label="demo-sim-seat-b",
            is_demo_simulated=True,
        )
        adj1 = adjudicate_task(store, task_id=task_id)

        # 4. Restore protected region from verified baseline, preserving enlarged handle inside edit_rect.
        restored_info = restore_task_candidate(
            store,
            task_id=task_id,
            output_path=revised_path,
        )

        # 5. Round 2: register restored candidate, export fresh packets, submit DEMO SIMULATED approvals, adjudicate -> PASS.
        cand2 = register_candidate(
            store,
            task_id=task_id,
            image_path=revised_path,
            note="Demo round 2: protected region restored from baseline; enlarged handle retained.",
        )
        pkts2 = export_task_review_packets(store, task_id=task_id, out_dir=packets_r2_dir)
        submit_2d_review(
            store,
            task_id=task_id,
            seat="A",
            receipt_code=pkts2["seats"]["A"]["receipt_code"],
            packet_sha256=pkts2["seats"]["A"]["packet_sha256"],
            subject_rgba_sha256=pkts2["seats"]["A"]["subject_rgba_sha256"],
            verdict="approve",
            evidence=[
                "[DEMO SIMULATED] Top brass arch handle has strong clear silhouette and clean highlights.",
                "[DEMO SIMULATED] Center lampshade crimson-ivory diamond crest is crisp and well balanced.",
            ],
            summary="[DEMO SIMULATED] Approve: silhouette and focal detail both read cleanly.",
            reviewer_label="demo-sim-seat-a",
            is_demo_simulated=True,
        )
        submit_2d_review(
            store,
            task_id=task_id,
            seat="B",
            receipt_code=pkts2["seats"]["B"]["receipt_code"],
            packet_sha256=pkts2["seats"]["B"]["packet_sha256"],
            subject_rgba_sha256=pkts2["seats"]["B"]["subject_rgba_sha256"],
            verdict="approve",
            evidence=[
                "[DEMO SIMULATED] Top handle is enlarged cleanly relative to reference_01.png.",
                "[DEMO SIMULATED] Lampshade crimson diamond emblem and lower body match reference_01.png.",
            ],
            summary="[DEMO SIMULATED] Approve: enlarged handle matches requirement and protected details remain intact.",
            reviewer_label="demo-sim-seat-b",
            is_demo_simulated=True,
        )
        adj2 = adjudicate_task(store, task_id=task_id)

        # 6. Simulated demo sign-off + real clean delivery export.
        signoff_info = signoff_task(
            store,
            task_id=task_id,
            signer="demo-author-simulated",
            confirmed=True,
            candidate_sha256=cand2["file_sha256"],
            note="[DEMO SIMULATED] Demo walkthrough sign-off.",
            is_demo_simulated=True,
        )
        delivery_info = deliver_task(store, task_id=task_id, out_dir=delivery_dir)

        # 7. Render intuitive 4-panel before/after comparison PNG exclusively.
        comp_bytes = _build_comparison_sheet_bytes(
            baseline_path=baseline_path,
            bad_path=bad_path,
            revised_path=revised_path,
            final_path=delivery_dir / "final_asset.png",
            outside_diff_mask=outside_diff_mask,
            bad_outside_px=bad_report.protected_changed_pixels,
            revised_outside_px=restored_info["after_protected_changed_pixels"],
            revised_inside_px=restored_info["inside_changed_pixels"],
        )
        claim.write_bytes_exclusive("04_comparison.png", comp_bytes)

        summary_payload: dict[str, Any] = {
            "ok": True,
            "demo_notice": (
                "SIMULATED DEMO OPINIONS ONLY. This demo uses pre-scripted opinions solely to "
                "demonstrate the end-to-end workflow without keys. Production CLI commands NEVER auto-vote."
            ),
            "isolation_claim": ISOLATION_CLAIM,
            "task_id": task_id,
            "edit_rect": LANTERN_EDIT_RECT.to_dict(),
            "round_1": {
                "candidate_id": cand1["candidate_id"],
                "rgba_sha256": cand1["rgba_sha256"],
                "protected_changed_pixels": bad_report.protected_changed_pixels,
                "inside_changed_pixels": bad_report.inside_changed_pixels,
                "adjudication_outcome": adj1["adjudication"]["outcome"],
                "reasons": adj1["adjudication"]["reasons"],
            },
            "restoration": {
                "before_protected_changed_pixels": restored_info["before_protected_changed_pixels"],
                "after_protected_changed_pixels": restored_info["after_protected_changed_pixels"],
                "inside_changed_pixels": restored_info["inside_changed_pixels"],
            },
            "round_2": {
                "candidate_id": cand2["candidate_id"],
                "rgba_sha256": cand2["rgba_sha256"],
                "protected_changed_pixels": cand2["protected_region"]["protected_changed_pixels"],
                "adjudication_outcome": adj2["adjudication"]["outcome"],
                "reasons": adj2["adjudication"]["reasons"],
            },
            "signoff_id": signoff_info["signoff_id"],
            "delivery": {
                "files": ["delivery/final_asset.png", "delivery/manifest.json"],
                "artifact_file_sha256": delivery_info["artifact_file_sha256"],
                "artifact_rgba_sha256": delivery_info["artifact_rgba_sha256"],
            },
            "outputs": [
                "01_baseline_lantern.png",
                "02_bad_candidate_lantern.png",
                "03_revised_lantern.png",
                "04_comparison.png",
                "delivery/final_asset.png",
                "delivery/manifest.json",
                "demo_report.md",
                "demo_summary.json",
                "packets_round_1/",
                "packets_round_2/",
                "workspace/sfart.db",
            ],
        }

        claim.write_text_exclusive(
            "demo_summary.json",
            json.dumps(summary_payload, indent=2, ensure_ascii=False) + "\n",
        )

        report_md = f"""# SoloForge Art Automation — 虚构灯笼闭环演示报告

> **重要声明（模拟意见）**：本 `demo` 中的 A/B 评审意见与签收均由演示脚本**模拟生成**，仅用于无密钥离线体验完整流程。**正式流程命令严禁也不提供任何自动投票功能**，必须手工录入真实评审意见与作者明确签收。盲审包仅宣称**材料分离（`{ISOLATION_CLAIM}`）**，不声称能验证评审人身份。

## 场景摘要

- **任务 ID**：`{task_id}`
- **画布尺寸**：`256x256` RGBA（程序合成虚构灯笼，无真实项目素材）
- **可编辑矩形 (`edit_rect`)**：`x={LANTERN_EDIT_RECT.x}, y={LANTERN_EDIT_RECT.y}, w={LANTERN_EDIT_RECT.w}, h={LANTERN_EDIT_RECT.h}`（仅限顶部提手区域）
- **保护区规则**：矩形外任意像素的 RGBA 四通道改动 > 0 一律禁止签收

## 闭环步骤与量化结果

1. **原图基准 (`01_baseline_lantern.png`)**：窄小提手 + 灯罩中央深红菱形徽记。
2. **第 1 轮坏稿 (`02_bad_candidate_lantern.png`)**：
   - 矩形内放大了提手（改动 `{bad_report.inside_changed_pixels}` 像素），但**误删了矩形外灯罩徽记**。
   - 保护区逐像素检查：越界改动 **`{bad_report.protected_changed_pixels}` 像素**（> 0，禁止签收）。
   - A/B 匿名包导出至 `packets_round_1/`（去元数据 PNG + 独立随机回执码）。
   - 模拟双审裁决：**`{adj1["adjudication"]["outcome"]}`**（原因：`{", ".join(adj1["adjudication"]["reasons"])}`）。
3. **保护区基准恢复 (`03_revised_lantern.png`)**：
   - 从已校验基准逐像素还原矩形外全部 RGBA 像素，保留矩形内放大的提手。
   - 恢复后保护区越界改动：**`{restored_info["after_protected_changed_pixels"]}` 像素**（0 越界），矩形内提手改动保留 `{restored_info["inside_changed_pixels"]}` 像素。
4. **第 2 轮复审与签收**：
   - 新图登记触发第 2 轮，第 1 轮回执码自动失效；重新导出 `packets_round_2/` 独立匿名包。
   - 模拟双审裁决：**`{adj2["adjudication"]["outcome"]}`**。
   - 演示模拟签收后，重新校验存储原件并导出干净交付包 `delivery/`。

## 产出文件清单（相对工作目录）

| 文件 | 说明 |
| --- | --- |
| `01_baseline_lantern.png` | 原图基准（小提手 + 完整灯罩徽记） |
| `02_bad_candidate_lantern.png` | 第 1 轮坏稿（放大提手但误删灯罩徽记） |
| `03_revised_lantern.png` | 保护区恢复后的第 2 轮修订稿（放大提手 + 徽记完好） |
| `04_comparison.png` | 四联前后对比图（含可编辑框与红色越界高亮） |
| `delivery/final_asset.png` | 去元数据后的干净终稿 PNG |
| `delivery/manifest.json` | 去敏交付清单（不含回执码、评语或本机绝对路径） |
| `demo_summary.json` | 机器可读演示摘要 |
| `packets_round_1/`, `packets_round_2/` | 两轮 A/B 匿名盲审包 |
| `workspace/sfart.db` | SQLite 事务状态库与校验副本 |

## 目录安全说明

`demo` 在整个运行期间对 `--work` 持有独占目录锁，仅接受新目录或空目录，拒绝符号链接并绝不递归删除、覆盖或复用任何非空目录。如需再次运行演示，请为 `--work` 指定一个新的空目录。
"""
        claim.write_text_exclusive("demo_report.md", report_md)
        claim.commit()
    return summary_payload
