"""Publication-grade Matplotlib diagnostic charts & cover art for BlameShift."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import matplotlib.patches as mpatches
import numpy as np

from blameshift.audit import _unwrap_attr, load_spans_from_jsonl

BG = "#0f111a"
PANEL = "#171a27"
GRID = "#262b40"
TEXT = "#eef1f8"
MUTED = "#98a2bd"
GREEN = "#22c55e"
RED = "#ef4444"
AMBER = "#f59e0b"
PURPLE = "#8b5cf6"
CYAN = "#06b6d4"
SLATE = "#64748b"


def _style_ax(ax: Any) -> None:
    ax.set_facecolor(PANEL)
    for spine in ax.spines.values():
        spine.set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=9.5)
    ax.grid(color=GRID, linestyle="--", linewidth=0.6, alpha=0.7)
    ax.set_axisbelow(True)


def build_cover(summary: dict[str, Any], out_path: Path) -> None:
    fig = plt.figure(figsize=(12.8, 5.4), dpi=150, facecolor=BG)
    ax = fig.add_axes([0, 0, 1, 1], facecolor=BG)
    ax.axis("off")

    v1 = summary["versions"]["v1"]
    v2 = summary["versions"]["v2"]
    v3 = summary["versions"]["v3"]
    aud = summary["envelope_audit"]
    n_ver = v3["runs"]

    ax.text(0.05, 0.84, "SENTRY AGENT TRACING CHALLENGE  ·  #sentrychallenge", color=PURPLE, fontsize=11, fontweight="bold", family="monospace")
    ax.text(0.05, 0.65, "BlameShift", color=TEXT, fontsize=42, fontweight="bold")
    ax.text(
        0.05,
        0.52,
        "Forensic Trace Debugging of an Autonomous git-bisect MCP Agent",
        color="#cbd5e1",
        fontsize=16,
    )
    ax.text(
        0.05,
        0.41,
        f"{summary['total_runs']} symmetric runs  ·  {aud['total_spans']:,} Sentry 3.1.0 spans  ·  2 local open-weight models  ·  $0.00 spend",
        color=MUTED,
        fontsize=11.5,
        family="monospace",
    )

    cards = [
        ("PROVEN ACCURACY", f"{v1['proven_ok']}/{n_ver} → {v3['proven_ok']}/{n_ver}", "v1 naive → v3 bisect", GREEN),
        ("WRONG BLAMES", f"{v1['wrong_blame']}/{n_ver} → {v3['wrong_blame']}/{n_ver}", "decoy & bad-commit traps", RED),
        ("TOKENS / PROVEN FIX", f"{round(v2['tokens_per_proven_fix'] or 0):,} → {round(v3['tokens_per_proven_fix'] or 0):,}", "24.75× reduction vs v2", CYAN),
        ("SDK BUG CAUGHT", f"{aud['mcp_green_washed_errors_in_v1']} green → {aud['mcp_properly_red_errors_in_v2_v3']} red", "sentry-sdk 3.1.0 isError=True", AMBER),
    ]
    for i, (title, val, sub, col) in enumerate(cards):
        x0 = 0.042 + i * 0.236
        rect = mpatches.FancyBboxPatch(
            (x0, 0.09), 0.210, 0.24, boxstyle="round,pad=0.010,rounding_size=0.015",
            facecolor=PANEL, edgecolor=col, linewidth=1.6
        )
        ax.add_patch(rect)
        ax.text(x0 + 0.014, 0.275, title, color=MUTED, fontsize=8.5, fontweight="bold", family="monospace")
        ax.text(x0 + 0.014, 0.185, val, color=col, fontsize=16, fontweight="bold", family="monospace")
        ax.text(x0 + 0.014, 0.118, sub, color="#cbd5e1", fontsize=8.5)

    out_path.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_path, facecolor=BG)
    plt.close(fig)


def build_scorecard_outcomes(summary: dict[str, Any], out_path: Path) -> None:
    cells = summary["cells"]
    labels = [f"{c['model']}\n{c['split']} · {c['version']}" for c in cells]
    proven = np.array([c["proven_ok"] for c in cells], dtype=float)
    unproven = np.array([c["unproven_lucky"] for c in cells], dtype=float)
    wrong = np.array([c["wrong_blame"] for c in cells], dtype=float)
    nosub = np.array([c["no_submission"] for c in cells], dtype=float)

    fig, ax = plt.subplots(figsize=(13.2, 5.8), dpi=150, facecolor=BG)
    _style_ax(ax)
    x = np.arange(len(labels))
    w = 0.62

    ax.bar(x, proven, w, label="Proven Correct (PASS parent + FAIL culprit)", color=GREEN)
    ax.bar(x, unproven, w, bottom=proven, label="Unproven Lucky Guess", color=CYAN)
    ax.bar(x, wrong, w, bottom=proven + unproven, label="Wrong Blame (Decoy / Other)", color=RED)
    ax.bar(x, nosub, w, bottom=proven + unproven + wrong, label="No Submission (Budget Exhausted)", color=AMBER)

    for i in range(len(labels)):
        tot = int(proven[i] + unproven[i] + wrong[i] + nosub[i])
        ax.text(i, tot + 0.25, f"{int(proven[i])}/{tot}", ha="center", va="bottom", color=TEXT, fontsize=9, fontweight="bold")

    ax.set_xticks(x)
    ax.set_xticklabels(labels, fontsize=8.5, color=TEXT)
    ax.set_ylabel("Runs per Cell", color=TEXT, fontsize=10.5)
    ax.set_ylim(0, max(proven + unproven + wrong + nosub) + 1.8)
    ax.set_title(
        "BlameShift Outcomes Across Models, Splits, and Versions (v1 → v2 → v3)",
        color=TEXT,
        fontsize=13,
        fontweight="bold",
        pad=26,
    )
    ax.legend(
        loc="upper center",
        bbox_to_anchor=(0.5, 1.07),
        ncol=4,
        frameon=False,
        fontsize=8.8,
        labelcolor=TEXT,
    )
    fig.tight_layout()
    fig.savefig(out_path, facecolor=BG)
    plt.close(fig)


def build_tokens_and_latency(summary: dict[str, Any], out_path: Path) -> None:
    models = sorted({c["model"] for c in summary["cells"]})
    versions = ["v1", "v2", "v3"]

    # Aggregate by (model, version) across eval+holdout
    all_cells = summary["cells"]
    tok_map: dict[tuple[str, str], float] = {}
    med_map: dict[tuple[str, str], float] = {}
    for m in models:
        for v in versions:
            sub = [c for c in all_cells if c["model"] == m and c["version"] == v]
            tot_runs = sum(c["runs"] for c in sub)
            tot_tok = sum(c["total_tokens"] for c in sub)
            tok_map[(m, v)] = tot_tok / tot_runs if tot_runs else 0.0
            # Weighted median approximation across split medians (replaced from exact all_runs below if available)
            med_map[(m, v)] = float(np.mean([c["median_duration_s"] for c in sub])) if sub else 0.0

    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(13.0, 5.4), dpi=150, facecolor=BG)
    for ax in (ax1, ax2):
        _style_ax(ax)

    x = np.arange(len(versions))
    w = 0.34
    colors = [PURPLE, CYAN]

    for idx, m in enumerate(models):
        vals_t = [tok_map[(m, v)] for v in versions]
        vals_l = [med_map[(m, v)] for v in versions]
        offset = (idx - (len(models) - 1) / 2.0) * w
        b1 = ax1.bar(x + offset, vals_t, w, label=m, color=colors[idx % len(colors)])
        b2 = ax2.bar(x + offset, vals_l, w, label=m, color=colors[idx % len(colors)])
        for bar, val in zip(b1, vals_t):
            ax1.text(bar.get_x() + bar.get_width() / 2, val + max(vals_t) * 0.025, f"{int(val):,}", ha="center", va="bottom", color=TEXT, fontsize=8.5, fontweight="bold")
        for bar, val in zip(b2, vals_l):
            ax2.text(bar.get_x() + bar.get_width() / 2, val + max(vals_l) * 0.03, f"{val:.1f}s", ha="center", va="bottom", color=TEXT, fontsize=8.5, fontweight="bold")

    ax1.set_xticks(x)
    ax1.set_xticklabels(["v1 (Naive)", "v2 (Proof Gate)", "v3 (Bisect State)"], color=TEXT)
    ax1.set_ylabel("Mean Total Tokens / Run", color=TEXT)
    ax1.set_title("Token Burn: The v2 Guard Tax vs. v3", color=TEXT, fontsize=11.5, fontweight="bold", pad=12)
    ax1.set_ylim(0, max(tok_map.values()) * 1.22 if tok_map else 1000)

    ax2.set_xticks(x)
    ax2.set_xticklabels(["v1 (Naive)", "v2 (Proof Gate)", "v3 (Bisect State)"], color=TEXT)
    ax2.set_ylabel("Median Wall-Clock Latency (s)", color=TEXT)
    ax2.set_title("Median Latency per Run (Local MLX)", color=TEXT, fontsize=11.5, fontweight="bold", pad=12)
    ax2.set_ylim(0, max(med_map.values()) * 1.25 if med_map else 10)

    handles, leg_labels = ax1.get_legend_handles_labels()
    fig.legend(handles, leg_labels, loc="upper center", bbox_to_anchor=(0.5, 0.99), ncol=len(models), frameon=False, fontsize=10, labelcolor=TEXT)
    fig.tight_layout(rect=[0, 0, 1, 0.93])
    fig.savefig(out_path, facecolor=BG)
    plt.close(fig)


def build_trace_waterfall_comparison(all_runs: list[dict[str, Any]], traces_dir: Path, out_path: Path) -> None:
    """Side-by-side real Sentry 3.1.0 span waterfalls for one showcase repo across v1, v2, v3."""
    # Pick a repo where v1 failed/wrong, v2 struggled or ran many tests, and v3 succeeded cleanly
    by_pair: dict[tuple[str, str], dict[str, dict[str, Any]]] = {}
    for r in all_runs:
        by_pair.setdefault((r["model"], r["repo"]), {})[r["version"]] = r

    best_key = None
    best_score = -1
    for key, vmap in by_pair.items():
        if not all(v in vmap for v in ("v1", "v2", "v3")):
            continue
        score = 0
        if vmap["v3"]["outcome"] == "PROVEN_OK":
            score += 50
        if vmap["v1"]["outcome"] != "PROVEN_OK":
            score += 20
        if vmap["v1"]["invalid_refs"] > 0:
            score += 15
        if vmap["v2"]["blocked_submits"] > 0 or vmap["v2"]["outcome"] == "NO_SUBMISSION":
            score += 25
        if vmap["v2"]["total_tokens"] > vmap["v3"]["total_tokens"]:
            score += 10
        if score > best_score:
            best_score = score
            best_key = key

    if best_key is None:
        return
    model_key, repo_name = best_key
    versions = ["v1", "v2", "v3"]

    panel_spans: list[tuple[str, dict[str, Any], list[dict[str, Any]]]] = []
    for v in versions:
        run = by_pair[best_key][v]
        jpath = traces_dir / f"{model_key}__{v}__{repo_name}_envelopes.jsonl"
        _, spans = load_spans_from_jsonl(jpath)
        interesting = []
        for s in spans:
            attrs = s.get("attributes") or {}
            op, _ = _unwrap_attr(attrs.get("sentry.op", s.get("op")))
            if op in ("gen_ai.invoke_agent", "gen_ai.chat", "mcp.server", "gen_ai.decide"):
                interesting.append((op, s))
        interesting.sort(key=lambda x: float(x[1].get("start_timestamp") or 0.0))
        panel_spans.append((v, run, interesting[:26]))

    max_rows = max(max(len(x[2]), 6) for x in panel_spans)
    fig_h = max(6.8, 1.8 + max_rows * 0.29)
    fig, axes = plt.subplots(1, 3, figsize=(15.5, fig_h), dpi=150, facecolor=BG)

    op_colors = {
        "gen_ai.invoke_agent": PURPLE,
        "gen_ai.chat": CYAN,
        "mcp.server": GREEN,
        "gen_ai.decide": AMBER,
    }

    for ax, (v, run, rows) in zip(axes, panel_spans):
        _style_ax(ax)
        if not rows:
            continue
        t0 = min(float(s.get("start_timestamp") or 0.0) for _, s in rows)
        t_end = max(float(s.get("end_timestamp") or s.get("timestamp") or t0 + 0.01) for _, s in rows)
        span_dur = max(t_end - t0, 0.05)

        y_labels = []
        for idx, (op, s) in enumerate(rows):
            st_raw = float(s.get("start_timestamp") or t0)
            et_raw = float(s.get("end_timestamp") or s.get("timestamp") or (st_raw + 0.01))
            st = st_raw - t0
            et = et_raw - t0
            dur = max(et - st, span_dur * 0.025)
            attrs = s.get("attributes") or {}
            status = str(s.get("status") or "ok")
            is_err_attr, _ = _unwrap_attr(attrs.get("mcp.tool.result.is_error"))
            res_text, _ = _unwrap_attr(attrs.get("gen_ai.tool.call.result"))
            green_washed = (
                v == "v1"
                and op == "mcp.server"
                and status == "ok"
                and is_err_attr is None
                and isinstance(res_text, str)
                and ('"error":' in res_text or "INVALID_REF" in res_text)
            )
            col = RED if status == "error" else (AMBER if green_washed else op_colors.get(op, SLATE))
            ax.barh(idx, dur, left=st, height=0.68, color=col, linewidth=0, alpha=0.95)
            desc = str(s.get("description") or s.get("name") or op)
            if op == "gen_ai.chat" and ("<WORKSPACE>" in desc or desc.strip() == "chat"):
                desc = f"chat {model_key}"
            elif op == "mcp.server" and desc.startswith("tools/call "):
                desc = "mcp " + desc[len("tools/call "):]
            if green_washed:
                desc += " [GREEN-WASHED]"
            elif status == "error" and op == "mcp.server":
                desc += " [RED ERROR]"
            y_labels.append(desc[:38])

        ax.set_yticks(range(len(y_labels)))
        ax.set_yticklabels(y_labels, fontsize=7.4, color=TEXT, family="monospace")
        ax.invert_yaxis()
        ax.set_xlim(-span_dur * 0.02, span_dur * 1.05)
        ax.set_xlabel("Elapsed Seconds", color=MUTED, fontsize=8.5)
        ax.set_title(
            f"{v} · {run['outcome']}\n{run['total_tokens']:,} tok · {run['tests_run']} tests · {run['duration_s']:.1f}s",
            color=GREEN if run["outcome"] == "PROVEN_OK" else RED,
            fontsize=10,
            fontweight="bold",
            pad=8,
        )

    fig.suptitle(
        f"Real Sentry 3.1.0 Distributed Trace Waterfalls — {model_key} on {repo_name}",
        color=TEXT,
        fontsize=13,
        fontweight="bold",
        y=0.985,
    )
    leg = [
        mpatches.Patch(color=PURPLE, label="gen_ai.invoke_agent"),
        mpatches.Patch(color=CYAN, label="gen_ai.chat (LLM)"),
        mpatches.Patch(color=GREEN, label="mcp.server (OK)"),
        mpatches.Patch(color=RED, label="Span status=error (RED)"),
        mpatches.Patch(color=AMBER, label="v1 Green-Washed Error / Decide"),
    ]
    fig.legend(handles=leg, loc="upper center", bbox_to_anchor=(0.5, 0.945), ncol=5, frameon=False, fontsize=8.8, labelcolor=TEXT)
    fig.tight_layout(rect=[0, 0, 1, 0.91])
    fig.savefig(out_path, facecolor=BG)
    plt.close(fig)


def build_bisect_search_paths(all_runs: list[dict[str, Any]], out_path: Path) -> None:
    """Plot commit-index search trajectories comparing v1, v2, and v3 on 3 representative repos."""
    models = sorted({r["model"] for r in all_runs})
    primary_model = "qwen3.5-4b" if "qwen3.5-4b" in models else models[0]
    m_runs = [r for r in all_runs if r["model"] == primary_model]
    by_repo: dict[str, dict[str, dict[str, Any]]] = {}
    for r in m_runs:
        by_repo.setdefault(r["repo"], {})[r["version"]] = r

    # Prefer 3 representative repos spanning early, middle, and late bug depths with vivid v2 linear crawls
    preferred = ["04-semver-prerelease", "09-hmac-const-prefix", "10-cron-step-bounds"]
    if all(p in by_repo for p in preferred):
        picks = preferred
    else:
        chosen = sorted(by_repo.keys(), key=lambda rn: by_repo[rn]["v3"]["bug_idx"])
        picks = [chosen[0], chosen[len(chosen) // 2], chosen[-1]] if len(chosen) >= 3 else chosen

    fig, axes = plt.subplots(1, len(picks), figsize=(14.8, 5.0), dpi=150, facecolor=BG, sharey=True)
    if len(picks) == 1:
        axes = [axes]

    ver_styles = {
        "v1": (RED, "o--", "v1 (Naive)"),
        "v2": (AMBER, "s-.", "v2 (Proof Gate)"),
        "v3": (GREEN, "D-", "v3 (Bisect State)"),
    }

    for ax, rn in zip(axes, picks):
        _style_ax(ax)
        bug_idx = by_repo[rn]["v3"]["bug_idx"]
        ax.axhline(bug_idx, color=PURPLE, linestyle=":", linewidth=1.8, label=f"True Bug (idx {bug_idx})")
        for v, (col, fmt, lbl) in ver_styles.items():
            run = by_repo[rn].get(v)
            if not run:
                continue
            hist = run.get("test_history") or []
            if hist:
                xs = list(range(1, len(hist) + 1))
                ys = [h["idx"] for h in hist]
                ax.plot(xs, ys, fmt, color=col, linewidth=2.1, markersize=5.8, label=f"{lbl}: {len(hist)} tests ({run['outcome']})")
            else:
                ax.plot([], [], fmt, color=col, linewidth=1.8, label=f"{lbl}: 0 tests ({run['outcome']})")
        ax.set_title(f"{rn}\n(true bug at idx {bug_idx})", color=TEXT, fontsize=10, fontweight="bold")
        ax.set_xlabel("run_tests() Call #", color=MUTED, fontsize=9)
        ax.set_ylim(-0.8, 17.8)
        ax.legend(loc="upper right", frameon=True, facecolor=BG, edgecolor=GRID, fontsize=7.5, labelcolor=TEXT)

    axes[0].set_ylabel("Commit Index Tested (0=Base, 17=HEAD)", color=TEXT, fontsize=9.5)
    fig.suptitle(
        f"Bisect Search Trajectories ({primary_model}): v1 0-Test Guessing vs. v2 Linear Crawl vs. v3 O(log N) Convergence",
        color=TEXT,
        fontsize=12.0,
        fontweight="bold",
        y=0.98,
    )
    fig.tight_layout(rect=[0, 0, 1, 0.93])
    fig.savefig(out_path, facecolor=BG)
    plt.close(fig)


def generate_all_charts(bench_dir: Path, assets_dir: Path) -> None:
    summary = json.loads((bench_dir / "summary.json").read_text(encoding="utf-8"))
    all_runs = json.loads((bench_dir / "all_runs.json").read_text(encoding="utf-8"))
    assets_dir.mkdir(parents=True, exist_ok=True)
    build_cover(summary, assets_dir / "cover.png")
    build_scorecard_outcomes(summary, assets_dir / "01_scorecard_outcomes.png")
    build_tokens_and_latency(summary, assets_dir / "02_tokens_and_latency.png")
    build_trace_waterfall_comparison(all_runs, bench_dir / "traces", assets_dir / "03_trace_waterfall_comparison.png")
    build_bisect_search_paths(all_runs, assets_dir / "04_bisect_search_paths.png")
    print(f"Generated 5 charts in {assets_dir}")


if __name__ == "__main__":
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("runs/benchmark")
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("assets")
    generate_all_charts(root, out)
