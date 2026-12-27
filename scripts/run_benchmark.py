#!/usr/bin/env python3
"""Run the full symmetric BlameShift benchmark on Mac Apple Silicon MLX models ($0.00 spend).

Supports running the complete 72-run suite (2 models x 3 versions x 12 repos) or a curated
12-run live Sentry Cloud hero subset when --live-hero is passed with SENTRY_DSN set.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from blameshift.repos import REPO_SPECS
from blameshift.runner import find_free_port, run_single_cell, summarize_benchmark, wait_for_tcp

MLX_PYTHON = Path(os.environ.get("BLAMESHIFT_MLX_PYTHON", sys.executable))
MODELS_DIR = Path(os.environ.get("BLAMESHIFT_MODELS_DIR", "./models"))

MODEL_CONFIGS = [
    {
        "key": "qwen3.5-4b",
        "path": str(MODELS_DIR / "Qwen3.5-4B-MLX-4bit"),
        "trust_remote_code": False,
    },
    {
        "key": "lfm3-1.7b",
        "path": str(MODELS_DIR / "LFM3-1.7B-MLX-8bit"),
        "trust_remote_code": True,
    },
]

# 2 dramatic showcase repos for fast live Sentry Cloud streaming:
# - 09-hmac-const-prefix (v1 WRONG_DECOY, v2 linear crawl, v3 lfm3 RED recovery -> PROVEN_OK)
# - 10-cron-step-bounds (v1 11 green-washed INVALID_REF spans, v2 RED PROOF_REQUIRED, v3 6-step bisect)
HERO_REPOS = {"09-hmac-const-prefix", "10-cron-step-bounds"}


def start_mlx_server(model_cfg: dict[str, Any], port: int, log_path: Path) -> tuple[subprocess.Popen[str], Any]:
    cmd = [
        str(MLX_PYTHON),
        "-m",
        "mlx_lm",
        "server",
        "--model",
        model_cfg["path"],
        "--host",
        "127.0.0.1",
        "--port",
        str(port),
        "--temp",
        "0.0",
        "--max-tokens",
        "512",
        "--prompt-cache-size",
        "2",
        "--chat-template-args",
        '{"enable_thinking": false}',
    ]
    if model_cfg.get("trust_remote_code"):
        cmd.append("--trust-remote-code")
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_fh = log_path.open("w", encoding="utf-8")
    proc = subprocess.Popen(cmd, stdout=log_fh, stderr=subprocess.STDOUT, text=True)
    wait_for_tcp("127.0.0.1", port, timeout_s=60.0)
    # Wait for /v1/models readiness
    deadline = time.perf_counter() + 60.0
    while time.perf_counter() < deadline:
        try:
            r = httpx.get(f"http://127.0.0.1:{port}/v1/models", timeout=3.0)
            if r.status_code == 200:
                return proc, log_fh
        except Exception:
            pass
        if proc.poll() is not None:
            log_fh.close()
            err = log_path.read_text(encoding="utf-8", errors="replace")[-800:]
            raise RuntimeError(f"mlx_lm.server exited early ({proc.returncode}): {err}")
        time.sleep(0.5)
    raise TimeoutError(f"mlx_lm.server for {model_cfg['key']} not ready within 60s")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="runs/benchmark", help="Output directory")
    ap.add_argument("--live-hero", action="store_true", help="Run curated 12-run hero subset (streams to SENTRY_DSN if set)")
    ap.add_argument("--models", default="qwen3.5-4b,lfm3-1.7b", help="Comma-separated model keys")
    ap.add_argument("--versions", default="v1,v2,v3", help="Comma-separated versions")
    ap.add_argument("--max-steps", type=int, default=12)
    ap.add_argument("--merge-existing", action="store_true", help="Keep prior results for unselected versions/models in all_runs.json")
    args = ap.parse_args()

    out_dir = Path(args.out).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    live_dsn = os.environ.get("SENTRY_DSN", "").strip() or None
    if args.live_hero and not live_dsn:
        print("[WARN] --live-hero requested without SENTRY_DSN; capturing local scrubbed envelopes only.", flush=True)

    wanted_models = {m.strip() for m in args.models.split(",") if m.strip()}
    wanted_versions = [v.strip() for v in args.versions.split(",") if v.strip()]
    specs = [s for s in REPO_SPECS if (not args.live_hero or s.name in HERO_REPOS)]

    all_results: list[dict[str, Any]] = []
    t_start = time.perf_counter()

    for mcfg in MODEL_CONFIGS:
        if mcfg["key"] not in wanted_models:
            continue
        port = find_free_port()
        print(f"\n=== Starting mlx_lm.server for {mcfg['key']} on port {port} ===", flush=True)
        srv, log_fh = start_mlx_server(mcfg, port, out_dir / f"mlx_{mcfg['key']}.log")
        try:
            base_url = f"http://127.0.0.1:{port}/v1"
            for ver in wanted_versions:
                for spec in specs:
                    t0 = time.perf_counter()
                    res = run_single_cell(
                        spec=spec,
                        version=ver,
                        model_key=mcfg["key"],
                        model_id=mcfg["path"],
                        llm_base_url=base_url,
                        llm_api_key="local-mlx",
                        out_dir=out_dir,
                        live_dsn=live_dsn,
                        max_steps=args.max_steps,
                    )
                    all_results.append(res)
                    dt = time.perf_counter() - t0
                    print(
                        f"[{len(all_results):02d}] {mcfg['key']} | {ver} | {spec.name:24s} | "
                        f"{res['outcome']:14s} | tok={res['total_tokens']:5d} | tests={res['tests_run']:2d} | "
                        f"blk={res['blocked_submits']} | inv={res['invalid_refs']} | err={res['model_errors']} | {dt:.1f}s",
                        flush=True,
                    )
        finally:
            srv.terminate()
            try:
                srv.wait(timeout=10.0)
            except subprocess.TimeoutExpired:
                srv.kill()
                srv.wait(timeout=3.0)
            log_fh.close()

    existing_by_id: dict[str, dict[str, Any]] = {}
    if args.merge_existing and (out_dir / "all_runs.json").exists():
        for prev in json.loads((out_dir / "all_runs.json").read_text(encoding="utf-8")):
            existing_by_id[prev["run_id"]] = prev
    for r in all_results:
        existing_by_id[r["run_id"]] = r
    final_results = list(existing_by_id.values()) if args.merge_existing else all_results
    final_results.sort(key=lambda r: (r["model"], r["version"], r["repo"]))

    (out_dir / "all_runs.json").write_text(json.dumps(final_results, indent=2), encoding="utf-8")
    summary = summarize_benchmark(final_results, out_dir / "traces")
    summary["elapsed_s"] = round(time.perf_counter() - t_start, 2)
    (out_dir / "summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print("\n=== BENCHMARK COMPLETE ===", flush=True)
    print(json.dumps(summary["versions"], indent=2), flush=True)
    print("\n=== ENVELOPE AUDIT ===", flush=True)
    print(json.dumps(summary["envelope_audit"], indent=2), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
