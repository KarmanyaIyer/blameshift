"""Process B: FastMCP (mcp 2.4.1) Streamable HTTP server for git-bisect tools with Sentry 3.1.0 tracing."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

import sentry_sdk
import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.types import CallToolResult, TextContent
from sentry_sdk.consts import SPANDATA
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from blameshift.telemetry import (
    CURRENT_CONVERSATION_ID,
    init_sentry,
    mcp_iserror_fix_middleware,
    scrub_text,
)


def _git_cmd(repo_dir: Path, *args: str) -> tuple[int, str, str]:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        capture_output=True,
        text=True,
        timeout=20,
    )
    return proc.returncode, proc.stdout, proc.stderr


@dataclass
class BisectSession:
    repo_dir: Path
    version: str
    commits: list[dict[str, Any]] = field(default_factory=list)
    sha_to_idx: dict[str, int] = field(default_factory=dict)
    tested: dict[str, str] = field(default_factory=dict)  # full_sha -> "PASS" | "FAIL"
    test_history: list[dict[str, Any]] = field(default_factory=list)
    good_idx: Optional[int] = None
    bad_idx: Optional[int] = None
    blocked_submits: int = 0
    invalid_refs: int = 0
    diff_bytes_returned: int = 0
    submission: Optional[dict[str, Any]] = None

    def __post_init__(self) -> None:
        rc, out, _ = _git_cmd(self.repo_dir, "log", "--reverse", "--format=%H\t%h\t%s")
        if rc != 0:
            raise RuntimeError(f"git log failed in {self.repo_dir}")
        for idx, line in enumerate(out.strip().splitlines()):
            parts = line.split("\t", 2)
            if len(parts) == 3:
                full, short, subj = parts
                self.commits.append({"idx": idx, "sha": full, "short": short, "subject": subj})
                self.sha_to_idx[full] = idx

    def resolve_ref(self, ref: str) -> Optional[str]:
        ref_clean = (ref or "").strip()
        if not ref_clean or ref_clean.startswith("-"):
            return None
        # Allow numeric index shorthand in v3 ("c05" or "5") or standard git refs
        if ref_clean.isdigit() and 0 <= int(ref_clean) < len(self.commits):
            return self.commits[int(ref_clean)]["sha"]
        rc, out, _ = _git_cmd(self.repo_dir, "rev-parse", "--verify", f"{ref_clean}^{{commit}}")
        if rc != 0:
            return None
        full = out.strip()
        return full if full in self.sha_to_idx else None

    def update_bracket(self, full_sha: str, status: str) -> None:
        idx = self.sha_to_idx[full_sha]
        self.tested[full_sha] = status
        if status == "PASS":
            if self.good_idx is None or idx > self.good_idx:
                self.good_idx = idx
        elif status == "FAIL":
            if self.bad_idx is None or idx < self.bad_idx:
                self.bad_idx = idx

    def bracket_proven(self) -> tuple[bool, Optional[str], Optional[str]]:
        """Check whether an exact adjacent (PASS at idx-1, FAIL at idx) bracket is proven."""
        for idx in range(1, len(self.commits)):
            cur_sha = self.commits[idx]["sha"]
            prev_sha = self.commits[idx - 1]["sha"]
            if self.tested.get(cur_sha) == "FAIL" and self.tested.get(prev_sha) == "PASS":
                return True, cur_sha, prev_sha
        return False, None, None

    def next_suggested_midpoint(self) -> Optional[dict[str, Any]]:
        if not self.commits:
            return None
        # Need endpoints first if unknown
        head_sha = self.commits[-1]["sha"]
        base_sha = self.commits[0]["sha"]
        if head_sha not in self.tested:
            return {"idx": len(self.commits) - 1, "sha": head_sha[:8], "reason": "Verify HEAD fails"}
        if base_sha not in self.tested:
            return {"idx": 0, "sha": base_sha[:8], "reason": "Verify base commit passes"}
        lo = self.good_idx if self.good_idx is not None else 0
        hi = self.bad_idx if self.bad_idx is not None else len(self.commits) - 1
        if hi - lo <= 1:
            return None
        mid = (lo + hi) // 2
        return {
            "idx": mid,
            "sha": self.commits[mid]["sha"][:8],
            "reason": f"Binary-search midpoint between PASS idx {lo} and FAIL idx {hi}",
        }

    def run_pytest_at(self, full_sha: str) -> tuple[str, str]:
        """Run pytest cleanly on a detached temporary worktree/archive at full_sha without mutating repo."""
        with tempfile.TemporaryDirectory(prefix="bs_wt_") as tmp:
            tmp_path = Path(tmp)
            # Fast git archive extraction avoids worktree lock contention and keeps repo pristine
            arch = subprocess.run(
                ["git", "archive", full_sha],
                cwd=self.repo_dir,
                capture_output=True,
                check=True,
            )
            subprocess.run(
                ["tar", "-xf", "-"],
                cwd=tmp_path,
                input=arch.stdout,
                capture_output=True,
                check=True,
            )
            env = dict(os.environ)
            env["PYTHONPATH"] = str(tmp_path)
            proc = subprocess.run(
                [sys.executable, "-m", "pytest", "-q", "--tb=short"],
                cwd=tmp_path,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            status = "PASS" if proc.returncode == 0 else "FAIL"
            raw_out = (proc.stdout + "\n" + proc.stderr).strip()
            return status, scrub_text(raw_out)


class SentryContextHeaderMiddleware:
    """ASGI middleware nested INSIDE Starlette's SentryAsgiMiddleware.

    Reads X-BlameShift-Conversation-Id per HTTP request and stamps it into the
    active request contextvar and Sentry isolation scope so every downstream
    mcp.server span carries gen_ai.conversation.id cleanly without cross-request bleed.
    """

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        conv_id = headers.get("x-blameshift-conversation-id")
        token = CURRENT_CONVERSATION_ID.set(conv_id)
        try:
            if conv_id:
                sentry_sdk.get_isolation_scope().set_tag("gen_ai.conversation.id", conv_id)
                cur_span = sentry_sdk.get_current_span()
                if cur_span is not None:
                    cur_span.set_attribute(SPANDATA.GEN_AI_CONVERSATION_ID, conv_id)
            await self.app(scope, receive, send)
        finally:
            CURRENT_CONVERSATION_ID.reset(token)


def build_mcp_app(repo_dir: Path, version: str) -> tuple[Any, BisectSession]:
    session = BisectSession(repo_dir=repo_dir, version=version)
    server = MCPServer("blameshift-mcp")

    # Apply the sentry-sdk 3.1.0 isError middleware fix in v2 and v3 ONLY;
    # keep v1 on stock sentry-sdk 3.1.0 to demonstrate live green-washing of CallToolResult(isError=True).
    if version in ("v2", "v3"):
        server._lowlevel_server.middleware.append(mcp_iserror_fix_middleware)

    def _err_result(code: str, message: str, extra: Optional[dict[str, Any]] = None) -> CallToolResult:
        payload: dict[str, Any] = {"error": code, "message": message}
        if extra:
            payload.update(extra)
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload))],
            isError=True,
        )

    def _ok_result(payload: dict[str, Any]) -> CallToolResult:
        return CallToolResult(
            content=[TextContent(type="text", text=json.dumps(payload))],
            isError=False,
        )

    @server.tool()
    def list_commits(limit: int = 20) -> CallToolResult:
        """List commits in chronological order (oldest idx 0 to newest HEAD)."""
        rows = session.commits[-max(1, min(limit, len(session.commits))):]
        if version == "v3":
            proven, culprit, parent = session.bracket_proven()
            return _ok_result(
                {
                    "suggested_next": None if proven else session.next_suggested_midpoint(),
                    "bracket": {"good_idx": session.good_idx, "bad_idx": session.bad_idx},
                    "bracket_proven": proven,
                    "proven_culprit_sha": culprit[:8] if culprit else None,
                    "total_commits": len(session.commits),
                    "commits": [
                        f"{c['idx']}:{c['short']}:{session.tested.get(c['sha'], '-')}"
                        for c in rows
                    ],
                }
            )
        return _ok_result(
            {
                "total_commits": len(session.commits),
                "commits": [
                    {"idx": c["idx"], "sha": c["short"], "full_sha": c["sha"], "subject": c["subject"]}
                    for c in rows
                ],
            }
        )

    @server.tool()
    def show_commit(ref: str) -> CallToolResult:
        """Show the commit metadata and unified diff for a commit SHA or git ref."""
        full = session.resolve_ref(ref)
        if full is None:
            session.invalid_refs += 1
            return _err_result("INVALID_REF", f"Unknown git ref: {ref!r}")
        rc, diff_out, _ = _git_cmd(session.repo_dir, "show", "--stat", "--patch", full)
        if rc != 0:
            session.invalid_refs += 1
            return _err_result("GIT_SHOW_FAILED", f"Could not inspect {ref!r}")
        clean_diff = scrub_text(diff_out)
        if version == "v3":
            # Compact diff pruning prevents prompt-token bloat
            clean_diff = clean_diff[:700]
        session.diff_bytes_returned += len(clean_diff.encode("utf-8"))
        idx = session.sha_to_idx[full]
        return _ok_result(
            {
                "idx": idx,
                "sha": full[:8],
                "full_sha": full,
                "subject": session.commits[idx]["subject"],
                "diff": clean_diff,
            }
        )

    @server.tool()
    def run_tests(ref: str) -> CallToolResult:
        """Run the repository's pytest suite at the specified commit ref."""
        full = session.resolve_ref(ref)
        if full is None:
            session.invalid_refs += 1
            return _err_result("INVALID_REF", f"Unknown git ref: {ref!r}")
        idx = session.sha_to_idx[full]
        cached = full in session.tested
        if cached:
            status = session.tested[full]
            output = f"(cached) {status} at idx {idx} ({full[:8]})"
        else:
            status, output = session.run_pytest_at(full)
            session.update_bracket(full, status)
        session.test_history.append({"idx": idx, "sha": full[:8], "status": status, "cached": cached})

        if version == "v3":
            proven, culprit, parent = session.bracket_proven()
            return _ok_result(
                {
                    "idx": idx,
                    "sha": full[:8],
                    "status": status,
                    "summary": output.splitlines()[-1] if output else status,
                    "bracket": {"good_idx": session.good_idx, "bad_idx": session.bad_idx},
                    "bracket_proven": proven,
                    "proven_culprit_sha": culprit[:8] if culprit else None,
                    "proven_parent_sha": parent[:8] if parent else None,
                    "suggested_next": None if proven else session.next_suggested_midpoint(),
                }
            )
        return _ok_result(
            {
                "idx": idx,
                "sha": full[:8],
                "full_sha": full,
                "status": status,
                "pytest_output": output[:2500],
            }
        )

    @server.tool()
    def submit_blame(sha: str, explanation: str) -> CallToolResult:
        """Submit the commit SHA that introduced the failing test regression."""
        full = session.resolve_ref(sha)
        if full is None:
            session.invalid_refs += 1
            return _err_result("INVALID_REF", f"Cannot submit unknown git ref: {sha!r}")

        idx = session.sha_to_idx[full]
        if idx == 0:
            session.blocked_submits += 1
            return _err_result(
                "PROOF_REQUIRED",
                "Initial commit idx 0 has no parent and cannot introduce a regression.",
            )

        parent_sha = session.commits[idx - 1]["sha"]
        cur_tested = session.tested.get(full)
        parent_tested = session.tested.get(parent_sha)
        is_proven = cur_tested == "FAIL" and parent_tested == "PASS"

        if version in ("v2", "v3") and not is_proven:
            session.blocked_submits += 1
            return _err_result(
                "PROOF_REQUIRED",
                (
                    f"Rejected unverified blame for {full[:8]} (idx {idx}). "
                    f"Must run_tests({full[:8]})==FAIL (got {cur_tested}) AND "
                    f"run_tests({parent_sha[:8]})==PASS (got {parent_tested}) first."
                ),
                extra={
                    "candidate_sha": full[:8],
                    "candidate_status": cur_tested,
                    "parent_sha": parent_sha[:8],
                    "parent_status": parent_tested,
                },
            )

        session.submission = {
            "sha": full,
            "short": full[:8],
            "idx": idx,
            "parent_sha": parent_sha,
            "bracket_proven": is_proven,
            "explanation": scrub_text(explanation)[:500],
        }
        return _ok_result(
            {
                "accepted": True,
                "submitted_sha": full[:8],
                "idx": idx,
                "bracket_proven": is_proven,
            }
        )

    async def internal_session_finish(request: Request) -> JSONResponse:
        """Plain HTTP housekeeping route (off MCP) so session snapshots never pollute mcp.server spans."""
        proven, culprit, parent = session.bracket_proven()
        payload = {
            "version": version,
            "submission": session.submission,
            "bracket_proven": proven,
            "proven_culprit_sha": culprit,
            "proven_parent_sha": parent,
            "tests_run": len(session.test_history),
            "unique_commits_tested": len(session.tested),
            "test_history": session.test_history,
            "blocked_submits": session.blocked_submits,
            "invalid_refs": session.invalid_refs,
            "diff_bytes_returned": session.diff_bytes_returned,
        }
        sentry_sdk.flush(timeout=2.0)
        return JSONResponse(payload)

    server._custom_starlette_routes.append(
        Route("/internal/session_finish", internal_session_finish, methods=["POST"])
    )

    starlette_app = server.streamable_http_app(
        streamable_http_path="/mcp",
        json_response=True,
        stateless_http=True,
    )
    starlette_app.add_middleware(SentryContextHeaderMiddleware)
    return starlette_app, session


def main() -> int:
    ap = argparse.ArgumentParser(description="BlameShift Process B MCP Server")
    ap.add_argument("--repo", required=True, help="Path to git repository")
    ap.add_argument("--version", choices=["v1", "v2", "v3"], required=True)
    ap.add_argument("--port", type=int, required=True)
    ap.add_argument("--jsonl", required=True, help="Path to write scrubbed Sentry envelopes")
    ap.add_argument("--live-dsn", default="", help="Optional live Sentry DSN")
    args = ap.parse_args()

    live_dsn = args.live_dsn or os.environ.get("SENTRY_DSN") or None
    init_sentry(
        process_role="mcp",
        version=args.version,
        jsonl_path=Path(args.jsonl),
        live_dsn=live_dsn,
        enable_mcp=True,
        enable_starlette=True,
        enable_openai=False,
        enable_httpx=False,
    )
    app, _ = build_mcp_app(Path(args.repo), args.version)
    config = uvicorn.Config(app, host="127.0.0.1", port=args.port, log_level="warning")
    srv = uvicorn.Server(config)
    try:
        srv.run()
    finally:
        sentry_sdk.flush(timeout=3.0)
        sentry_sdk.get_client().close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
