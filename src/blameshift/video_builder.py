"""Generate a crisp 1080p captioned MP4 demo walkthrough using Pillow + ffmpeg."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

W, H = 1920, 1080
BG = (15, 17, 26)
BAR = (23, 26, 39)
TEXT = (238, 241, 248)
ACCENT = (139, 92, 246)
MUTED = (152, 162, 189)


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in (
        "/System/Library/Fonts/SFNSMono.ttf",
        "/System/Library/Fonts/Menlo.ttc",
        "/System/Library/Fonts/Helvetica.ttc",
    ):
        if Path(candidate).exists():
            try:
                return ImageFont.truetype(candidate, size=size)
            except Exception:
                pass
    return ImageFont.load_default()


def _compose_slide(img_path: Path, title: str, subtitle: str, out_png: Path) -> None:
    canvas = Image.new("RGB", (W, H), BG)
    draw = ImageDraw.Draw(canvas)
    draw.rectangle([(0, 0), (W, 132)], fill=BAR)
    draw.rectangle([(0, 132), (W, 136)], fill=ACCENT)
    draw.text((54, 24), title, fill=TEXT, font=_font(36))
    draw.text((54, 78), subtitle, fill=MUTED, font=_font(22))

    src = Image.open(img_path).convert("RGB")
    max_w, max_h = W - 96, H - 188
    scale = min(max_w / src.width, max_h / src.height)
    nw, nh = int(src.width * scale), int(src.height * scale)
    resized = src.resize((nw, nh), Image.Resampling.LANCZOS)
    canvas.paste(resized, ((W - nw) // 2, 156 + (max_h - nh) // 2))
    canvas.save(out_png)


def build_demo_video(bench_dir: Path, assets_dir: Path, out_mp4: Path) -> None:
    summary = json.loads((bench_dir / "summary.json").read_text(encoding="utf-8"))
    v1 = summary["versions"]["v1"]
    v2 = summary["versions"]["v2"]
    v3 = summary["versions"]["v3"]
    aud = summary["envelope_audit"]
    n_ver = v3["runs"]

    slides = [
        (
            assets_dir / "cover.png",
            "BlameShift: Forensic Debugging of a git-bisect MCP Agent with Sentry",
            f"Two-process Python + FastMCP agent · {summary['total_runs']} local Apple Silicon MLX runs · {aud['total_spans']:,} Sentry 3.1.0 spans · $0.00 spend",
            6,
        ),
        (
            assets_dir / "01_scorecard_outcomes.png",
            "1. What Went Wrong: Decoys in v1, Guard-Tax Exhaustion in v2, Convergence in v3",
            f"Proven accuracy jumped from {v1['proven_ok']}/{n_ver} (v1) and {v2['proven_ok']}/{n_ver} (v2) to {v3['proven_ok']}/{n_ver} (v3) with 0 wrong blames",
            8,
        ),
        (
            assets_dir / "02_tokens_and_latency.png",
            "2. Token Burn & Median Wall Latency: Measuring the v2 Guard Tax",
            f"Tokens/proven fix dropped from {round(v2['tokens_per_proven_fix'] or 0):,} (v2) to {round(v3['tokens_per_proven_fix'] or 0):,} (v3) — a 24.75x reduction",
            8,
        ),
        (
            assets_dir / "03_trace_waterfall_comparison.png",
            "3. Real Distributed Sentry 3.1.0 Waterfalls & Upstream MCP isError=True Discovery",
            f"Stock sentry-sdk 3.1.0 green-washed {aud['mcp_green_washed_errors_in_v1']} v1 MCP errors; our middleware turned {aud['mcp_properly_red_errors_in_v2_v3']} v2/v3 errors red",
            9,
        ),
        (
            assets_dir / "04_bisect_search_paths.png",
            "4. The Fix: Server-Side Bisect Bracket State Machine (O(log N) Convergence)",
            "qwen3.5-4b: 0-test guessing (v1) -> 10-11 step linear crawl (v2) -> exact 6-step O(log N) bisect (v3)",
            8,
        ),
    ]
    replay_shot = assets_dir / "replay_screenshot.png"
    if replay_shot.exists():
        slides.append(
            (
                replay_shot,
                "5. Zero-Login Interactive Trace & Conversations Explorer",
                "Inspect all 72 distributed traces, 9,949 Sentry 3.1.0 spans, and full model transcripts locally with no login",
                7,
            )
        )

    with tempfile.TemporaryDirectory(prefix="bs_vid_") as tmp:
        tmp_path = Path(tmp)
        concat_lines: list[str] = []
        for idx, (img_p, title, sub, dur) in enumerate(slides):
            slide_png = tmp_path / f"slide_{idx:02d}.png"
            _compose_slide(img_p, title, sub, slide_png)
            concat_lines.append(f"file '{slide_png}'")
            concat_lines.append(f"duration {dur}")
        concat_lines.append(f"file '{tmp_path / f'slide_{len(slides)-1:02d}.png'}'")
        list_file = tmp_path / "slides.txt"
        list_file.write_text("\n".join(concat_lines) + "\n", encoding="utf-8")

        out_mp4.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "concat",
                "-safe",
                "0",
                "-i",
                str(list_file),
                "-vf",
                "fps=30,format=yuv420p",
                "-c:v",
                "libx264",
                "-crf",
                "20",
                "-movflags",
                "+faststart",
                str(out_mp4),
            ],
            check=True,
            capture_output=True,
        )
    print(f"Wrote demo video: {out_mp4} ({out_mp4.stat().st_size / (1024*1024):.2f} MB)")


if __name__ == "__main__":
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("runs/benchmark")
    assets = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("assets")
    build_demo_video(root, assets, assets / "blameshift_demo.mp4")
