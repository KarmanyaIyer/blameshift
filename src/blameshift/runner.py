"""Two-process benchmark runner spawning Process B (MCP server) + Process A (Agent)."""

from __future__ import annotations

import json
import os
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Optional

from blameshift.agent import run_agent_episode
from blameshift.audit import audit_envelope_files
from blameshift.repos import REPO_SPECS, RepoSpec, materialize_repo


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def wait_for_tcp(host: str, port: int, timeout_s: float = 15.0) -> None:
    """Raw TCP socket readiness check — produces ZERO stray HTTP Sentry traces."""
    deadline = time.perf_counter() + timeout_s
    while time.perf_counter() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError(f"Server did not open TCP port {host}:{port} within {timeout_s}s")


def run_single_cell(
    *,
    spec: RepoSpec,
    version: str,
    model_key: str,
    model_id: str,
    llm_base_url: str,
    llm_api_key: str,
    out_dir: Path,
    live_dsn: Optional[str] = None,
    max_steps: int = 12,
) -> dict[str, Any]:
    """Materialize repo, spawn Process B MCP server, execute Process A agent, cleanly stop Process B."""
    ws_dir = out_dir / "workspaces" / f"{model_key}__{version}__{spec.name}"
    repo_meta = materialize_repo(spec, ws_dir)

    traces_dir = out_dir / "traces"
    results_dir = out_dir / "results"
    traces_dir.mkdir(parents=True, exist_ok=True)
    results_dir.mkdir(parents=True, exist_ok=True)

    run_slug = f"{model_key}__{version}__{spec.name}"
    jsonl_path = traces_dir / f"{run_slug}_envelopes.jsonl"
    if jsonl_path.exists():
        jsonl_path.unlink()

    port = find_free_port()
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[1])
    if live_dsn:
        env["SENTRY_DSN"] = live_dsn
    else:
        env.pop("SENTRY_DSN", None)

    cmd = [
        sys.executable,
        "-m",
        "blameshift.mcp_server",
        "--repo",
        str(ws_dir),
        "--version",
        version,
        "--port",
        str(port),
        "--jsonl",
        str(jsonl_path),
    ]
    if live_dsn:
        cmd.extend(["--live-dsn", live_dsn])

    server_proc = subprocess.Popen(
        cmd,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        wait_for_tcp("127.0.0.1", port, timeout_s=15.0)
        result = run_agent_episode(
            repo_meta=repo_meta,
            version=version,
            model_key=model_key,
            model_id=model_id,
            llm_base_url=llm_base_url,
            llm_api_key=llm_api_key,
            mcp_url=f"http://127.0.0.1:{port}",
            jsonl_path=jsonl_path,
            live_dsn=live_dsn,
            max_steps=max_steps,
        )
    finally:
        server_proc.terminate()
        try:
            server_proc.wait(timeout=8.0)
        except subprocess.TimeoutExpired:
            server_proc.kill()
            server_proc.wait(timeout=3.0)

    res_path = results_dir / f"{run_slug}.json"
    res_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def summarize_benchmark(results: list[dict[str, Any]], traces_dir: Path) -> dict[str, Any]:
    by_cell: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    by_version: dict[str, list[dict[str, Any]]] = {}

    for r in results:
        key = (r["model"], r["split"], r["version"])
        by_cell.setdefault(key, []).append(r)
        by_version.setdefault(r["version"], []).append(r)

    def _agg(rows: list[dict[str, Any]]) -> dict[str, Any]:
        n = len(rows)
        proven = sum(1 for r in rows if r["outcome"] == "PROVEN_OK")
        wrong_decoy = sum(1 for r in rows if r["outcome"] == "WRONG_DECOY")
        wrong_other = sum(1 for r in rows if r["outcome"] == "WRONG_OTHER")
        unproven_lucky = sum(1 for r in rows if r["outcome"] == "UNPROVEN_LUCKY")
        no_sub = sum(1 for r in rows if r["outcome"] == "NO_SUBMISSION")
        total_toks = sum(r["total_tokens"] for r in rows)
        durations = [r["duration_s"] for r in rows]
        return {
            "runs": n,
            "proven_ok": proven,
            "wrong_blame": wrong_decoy + wrong_other,
            "wrong_decoy": wrong_decoy,
            "wrong_other": wrong_other,
            "unproven_lucky": unproven_lucky,
            "no_submission": no_sub,
            "total_tokens": total_toks,
            "mean_tokens": round(total_toks / n, 1) if n else 0.0,
            "tokens_per_proven_fix": round(total_toks / proven, 1) if proven else None,
            "median_duration_s": round(statistics.median(durations), 2) if durations else 0.0,
            "mean_duration_s": round(sum(durations) / n, 2) if n else 0.0,
            "mean_tests": round(sum(r["tests_run"] for r in rows) / n, 2) if n else 0.0,
            "blocked_submits": sum(r["blocked_submits"] for r in rows),
            "invalid_refs": sum(r["invalid_refs"] for r in rows),
            "model_errors": sum(r["model_errors"] for r in rows),
            "mean_diff_kb": round(sum(r["diff_kb"] for r in rows) / n, 2) if n else 0.0,
            "shadow_cost_usd": round(sum(r["shadow_cost_usd"] for r in rows), 6),
        }

    cells = []
    for (model, split, ver), rows in sorted(by_cell.items()):
        row = {"model": model, "split": split, "version": ver}
        row.update(_agg(rows))
        cells.append(row)

    versions = {ver: _agg(rows) for ver, rows in sorted(by_version.items())}
    jsonl_files = sorted(traces_dir.glob("*_envelopes.jsonl"))
    envelope_audit = audit_envelope_files(jsonl_files)

    return {
        "total_runs": len(results),
        "total_tokens": sum(r["total_tokens"] for r in results),
        "total_shadow_cost_usd": round(sum(r["shadow_cost_usd"] for r in results), 6),
        "actual_spend_usd": 0.0,
        "versions": versions,
        "cells": cells,
        "envelope_audit": envelope_audit,
    }
