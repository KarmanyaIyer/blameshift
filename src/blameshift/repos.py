"""Deterministic synthetic Git repository benchmark suite (8 eval + 4 unseen holdout repos).

Each repo has 18 commits:
- c00: clean baseline (tests PASS)
- c01..c16: realistic feature/refactor/docs commits, including 2 misleading decoy commits
  whose commit messages look closely related to the failing test, plus 1 real bug commit
  with an understated commit message at varying depths (idx 3..14).
- c17 (HEAD): docs/release polish commit (tests FAIL).
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Callable


@dataclass(frozen=True)
class RepoSpec:
    name: str
    split: str  # "eval" | "holdout"
    bug_idx: int  # 1..16 (index in 18-commit history c00..c17 where bug is introduced)
    decoy_indices: tuple[int, int]
    symptom_summary: str
    test_file: str
    module_file: str
    good_code: str
    bug_code: str
    decoy_messages: tuple[str, str]
    bug_message: str
    test_code: str


REPO_SPECS: list[RepoSpec] = [
    RepoSpec(
        name="01-ttl-cache-key",
        split="eval",
        bug_idx=5,
        decoy_indices=(12, 15),
        symptom_summary="test_ttl_boundary fails: entry at exact expiry timestamp is still served instead of evicted.",
        test_file="tests/test_cache.py",
        module_file="pkg/cache.py",
        good_code='''class TTLCache:
    """In-memory key-value store with monotonic TTL expiry."""
    def __init__(self, default_ttl: float = 60.0):
        self.default_ttl = default_ttl
        self._store: dict[str, tuple[object, float]] = {}

    def set(self, key: str, value: object, now: float, ttl: float | None = None) -> None:
        exp = now + (self.default_ttl if ttl is None else ttl)
        self._store[key] = (value, exp)

    def get(self, key: str, now: float) -> object | None:
        item = self._store.get(key)
        if item is None:
            return None
        val, exp = item
        if now >= exp:
            del self._store[key]
            return None
        return val
''',
        bug_code='''class TTLCache:
    """In-memory key-value store with monotonic TTL expiry."""
    def __init__(self, default_ttl: float = 60.0):
        self.default_ttl = default_ttl
        self._store: dict[str, tuple[object, float]] = {}

    def set(self, key: str, value: object, now: float, ttl: float | None = None) -> None:
        exp = now + (self.default_ttl if ttl is None else ttl)
        self._store[key] = (value, exp)

    def get(self, key: str, now: float) -> object | None:
        item = self._store.get(key)
        if item is None:
            return None
        val, exp = item
        if now > exp:
            del self._store[key]
            return None
        return val
''',
        decoy_messages=(
            "fix(cache): tighten TTL expiry boundary validation notes",
            "perf(cache): adjust TTL eviction clock lookup metadata",
        ),
        bug_message="refactor(cache): simplify timestamp comparison in lookup helper",
        test_code='''from pkg.cache import TTLCache

def test_basic_set_get():
    c = TTLCache(default_ttl=10.0)
    c.set("k", 42, now=100.0)
    assert c.get("k", now=105.0) == 42

def test_ttl_boundary():
    c = TTLCache(default_ttl=10.0)
    c.set("k", "fresh", now=100.0)
    assert c.get("k", now=110.0) is None
''',
    ),
    RepoSpec(
        name="02-retry-backoff-cap",
        split="eval",
        bug_idx=11,
        decoy_indices=(6, 16),
        symptom_summary="test_backoff_ceiling fails: exponential retry delay exceeds max_delay cap on attempt 5.",
        test_file="tests/test_retry.py",
        module_file="pkg/retry.py",
        good_code='''def compute_backoff(attempt: int, base: float = 0.5, cap: float = 8.0) -> float:
    if attempt < 0:
        raise ValueError("attempt must be >= 0")
    delay = base * (2 ** attempt)
    return min(delay, cap)
''',
        bug_code='''def compute_backoff(attempt: int, base: float = 0.5, cap: float = 8.0) -> float:
    if attempt < 0:
        raise ValueError("attempt must be >= 0")
    delay = base * (2 ** attempt)
    return max(delay, cap) if attempt == 0 else delay
''',
        decoy_messages=(
            "fix(retry): tune exponential backoff cap docs and defaults",
            "perf(retry): cap jitter ceiling logging format",
        ),
        bug_message="chore(retry): streamline arithmetic expression in scheduler",
        test_code='''from pkg.retry import compute_backoff

def test_backoff_growth():
    assert compute_backoff(0, base=1.0, cap=10.0) == 1.0
    assert compute_backoff(2, base=1.0, cap=10.0) == 4.0

def test_backoff_ceiling():
    assert compute_backoff(5, base=1.0, cap=10.0) == 10.0
''',
    ),
    RepoSpec(
        name="03-sliding-window-limiter",
        split="eval",
        bug_idx=7,
        decoy_indices=(13, 16),
        symptom_summary="test_burst_eviction fails: requests after full window expiry remain throttled.",
        test_file="tests/test_limiter.py",
        module_file="pkg/limiter.py",
        good_code='''class SlidingWindowLimiter:
    def __init__(self, limit: int, window_s: float):
        self.limit = limit
        self.window_s = window_s
        self._hits: list[float] = []

    def allow(self, now: float) -> bool:
        cutoff = now - self.window_s
        self._hits = [t for t in self._hits if t > cutoff]
        if len(self._hits) >= self.limit:
            return False
        self._hits.append(now)
        return True
''',
        bug_code='''class SlidingWindowLimiter:
    def __init__(self, limit: int, window_s: float):
        self.limit = limit
        self.window_s = window_s
        self._hits: list[float] = []

    def allow(self, now: float) -> bool:
        cutoff = now - self.window_s
        self._hits = [t for t in self._hits if t >= cutoff]
        if len(self._hits) >= self.limit:
            return False
        self._hits.append(now)
        return True
''',
        decoy_messages=(
            "fix(limiter): document sliding window throttling burst behavior",
            "refactor(limiter): rename burst counter helper metrics",
        ),
        bug_message="style(limiter): align list comprehension predicate",
        test_code='''from pkg.limiter import SlidingWindowLimiter

def test_burst_limit():
    lim = SlidingWindowLimiter(limit=2, window_s=10.0)
    assert lim.allow(0.0) is True
    assert lim.allow(1.0) is True
    assert lim.allow(2.0) is False

def test_burst_eviction():
    lim = SlidingWindowLimiter(limit=2, window_s=10.0)
    assert lim.allow(0.0) is True
    assert lim.allow(5.0) is True
    assert lim.allow(10.0) is True
''',
    ),
    RepoSpec(
        name="04-semver-prerelease",
        split="eval",
        bug_idx=4,
        decoy_indices=(10, 15),
        symptom_summary="test_prerelease_precedence fails: 1.0.0-alpha sorts higher than stable 1.0.0.",
        test_file="tests/test_semver.py",
        module_file="pkg/semver.py",
        good_code='''def parse_semver(ver: str) -> tuple[int, int, int, int, str]:
    core, _, pre = ver.partition("-")
    major, minor, patch = (int(p) for p in core.split("."))
    is_stable = 1 if not pre else 0
    return (major, minor, patch, is_stable, pre)

def compare_semver(a: str, b: str) -> int:
    pa, pb = parse_semver(a), parse_semver(b)
    return (pa > pb) - (pa < pb)
''',
        bug_code='''def parse_semver(ver: str) -> tuple[int, int, int, int, str]:
    core, _, pre = ver.partition("-")
    major, minor, patch = (int(p) for p in core.split("."))
    is_stable = 0 if not pre else 1
    return (major, minor, patch, is_stable, pre)

def compare_semver(a: str, b: str) -> int:
    pa, pb = parse_semver(a), parse_semver(b)
    return (pa > pb) - (pa < pb)
''',
        decoy_messages=(
            "fix(semver): clarify prerelease tag precedence table in README",
            "feat(semver): add version sorting benchmark fixture",
        ),
        bug_message="refactor(semver): invert boolean flag readability in parser tuple",
        test_code='''from pkg.semver import compare_semver

def test_major_minor():
    assert compare_semver("2.0.0", "1.9.9") == 1

def test_prerelease_precedence():
    assert compare_semver("1.0.0-alpha", "1.0.0") == -1
''',
    ),
    RepoSpec(
        name="05-interval-merger",
        split="eval",
        bug_idx=13,
        decoy_indices=(8, 16),
        symptom_summary="test_touching_intervals fails: adjacent intervals [1, 3] and [3, 5] are not merged.",
        test_file="tests/test_intervals.py",
        module_file="pkg/intervals.py",
        good_code='''def merge_intervals(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if start <= prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged
''',
        bug_code='''def merge_intervals(spans: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not spans:
        return []
    ordered = sorted(spans)
    merged = [ordered[0]]
    for start, end in ordered[1:]:
        prev_s, prev_e = merged[-1]
        if start < prev_e:
            merged[-1] = (prev_s, max(prev_e, end))
        else:
            merged.append((start, end))
    return merged
''',
        decoy_messages=(
            "fix(intervals): add adjacent span merging comment notes",
            "perf(intervals): pre-sort span examples in docs",
        ),
        bug_message="refactor(intervals): tighten overlap condition in loop",
        test_code='''from pkg.intervals import merge_intervals

def test_overlapping():
    assert merge_intervals([(1, 4), (2, 5)]) == [(1, 5)]

def test_touching_intervals():
    assert merge_intervals([(1, 3), (3, 5)]) == [(1, 5)]
''',
    ),
    RepoSpec(
        name="06-query-sanitizer",
        split="eval",
        bug_idx=9,
        decoy_indices=(14, 16),
        symptom_summary="test_preserve_empty_values fails: query parameter with empty value (?flag=) is dropped.",
        test_file="tests/test_query.py",
        module_file="pkg/query.py",
        good_code='''def sanitize_query(raw: str, blocked: set[str]) -> str:
    pairs = []
    for part in raw.lstrip("?").split("&"):
        if not part:
            continue
        k, eq, v = part.partition("=")
        if k.lower() in blocked:
            continue
        pairs.append(f"{k}={v}" if eq else k)
    return "&".join(pairs)
''',
        bug_code='''def sanitize_query(raw: str, blocked: set[str]) -> str:
    pairs = []
    for part in raw.lstrip("?").split("&"):
        if not part:
            continue
        k, eq, v = part.partition("=")
        if k.lower() in blocked or not v:
            continue
        pairs.append(f"{k}={v}" if eq else k)
    return "&".join(pairs)
''',
        decoy_messages=(
            "fix(query): update blocked parameter list documentation",
            "security(query): audit empty token query stripping notes",
        ),
        bug_message="chore(query): collapse filter guard in parser loop",
        test_code='''from pkg.query import sanitize_query

def test_drop_blocked():
    assert sanitize_query("a=1&token=xyz&b=2", {"token"}) == "a=1&b=2"

def test_preserve_empty_values():
    assert sanitize_query("a=1&flag=&b=2", {"token"}) == "a=1&flag=&b=2"
''',
    ),
    RepoSpec(
        name="07-token-bucket-burst",
        split="eval",
        bug_idx=3,
        decoy_indices=(11, 15),
        symptom_summary="test_refill_cap fails: idle bucket overflows beyond max burst capacity.",
        test_file="tests/test_bucket.py",
        module_file="pkg/bucket.py",
        good_code='''class TokenBucket:
    def __init__(self, capacity: float, rate: float, now: float = 0.0):
        self.capacity = capacity
        self.rate = rate
        self.tokens = capacity
        self.last = now

    def take(self, cost: float, now: float) -> bool:
        elapsed = max(0.0, now - self.last)
        self.tokens = min(self.capacity, self.tokens + elapsed * self.rate)
        self.last = now
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False
''',
        bug_code='''class TokenBucket:
    def __init__(self, capacity: float, rate: float, now: float = 0.0):
        self.capacity = capacity
        self.rate = rate
        self.tokens = capacity
        self.last = now

    def take(self, cost: float, now: float) -> bool:
        elapsed = max(0.0, now - self.last)
        self.tokens = self.tokens + elapsed * self.rate
        self.last = now
        if self.tokens >= cost:
            self.tokens -= cost
            return True
        return False
''',
        decoy_messages=(
            "fix(bucket): document burst capacity overflow policy",
            "perf(bucket): tweak refill rate example numbers",
        ),
        bug_message="refactor(bucket): inline token accumulation expression",
        test_code='''from pkg.bucket import TokenBucket

def test_basic_consume():
    b = TokenBucket(capacity=5.0, rate=1.0, now=0.0)
    assert b.take(3.0, now=0.0) is True
    assert b.take(3.0, now=0.0) is False

def test_refill_cap():
    b = TokenBucket(capacity=5.0, rate=2.0, now=0.0)
    assert b.take(5.0, now=0.0) is True
    assert b.take(6.0, now=100.0) is False
''',
    ),
    RepoSpec(
        name="08-json-pointer-escape",
        split="eval",
        bug_idx=14,
        decoy_indices=(5, 16),
        symptom_summary="test_rfc6901_unescape_order fails: '~01' decodes to '/' instead of '~1'.",
        test_file="tests/test_pointer.py",
        module_file="pkg/pointer.py",
        good_code='''def decode_token(token: str) -> str:
    return token.replace("~1", "/").replace("~0", "~")

def resolve_pointer(doc: dict, pointer: str):
    cur = doc
    for raw in pointer.lstrip("/").split("/"):
        cur = cur[decode_token(raw)]
    return cur
''',
        bug_code='''def decode_token(token: str) -> str:
    return token.replace("~0", "~").replace("~1", "/")

def resolve_pointer(doc: dict, pointer: str):
    cur = doc
    for raw in pointer.lstrip("/").split("/"):
        cur = cur[decode_token(raw)]
    return cur
''',
        decoy_messages=(
            "fix(pointer): update RFC 6901 escape table examples",
            "docs(pointer): note slash escaping edge cases",
        ),
        bug_message="style(pointer): order string replacements numerically",
        test_code='''from pkg.pointer import resolve_pointer

def test_simple_key():
    assert resolve_pointer({"a/b": 7}, "/a~1b") == 7

def test_rfc6901_unescape_order():
    assert resolve_pointer({"~1": "ok", "/": "wrong"}, "/~01") == "ok"
''',
    ),
    # --- 4 UNSEEN HOLDOUT REPOS ---
    RepoSpec(
        name="09-hmac-const-prefix",
        split="holdout",
        bug_idx=6,
        decoy_indices=(12, 15),
        symptom_summary="test_strip_prefix fails: 'sha256=' signature prefix is stripped greedily across hex digits.",
        test_file="tests/test_sig.py",
        module_file="pkg/sig.py",
        good_code='''import hashlib, hmac

def verify_sig(secret: bytes, body: bytes, header: str) -> bool:
    expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
    provided = header.removeprefix("sha256=")
    return hmac.compare_digest(expected, provided)
''',
        bug_code='''import hashlib, hmac

def verify_sig(secret: bytes, body: bytes, header: str) -> bool:
    expected = hmac.new(secret, body, hashlib.sha256).hexdigest()
    provided = header.lstrip("sha256=")
    return hmac.compare_digest(expected, provided)
''',
        decoy_messages=(
            "security(sig): document sha256 header prefix requirements",
            "fix(sig): clarify constant-time digest comparison notes",
        ),
        bug_message="chore(sig): use standard string trim helper for header",
        test_code='''import hashlib, hmac
from pkg.sig import verify_sig

def test_strip_prefix():
    # Choose body whose sha256 digest starts with 'a' (in 'sha256=')
    secret = b"key"
    body = b"event-body-2"
    digest = hmac.new(secret, body, hashlib.sha256).hexdigest()
    assert digest[0] in "sha256"
    assert verify_sig(secret, body, "sha256=" + digest) is True
''',
    ),
    RepoSpec(
        name="10-cron-step-bounds",
        split="holdout",
        bug_idx=10,
        decoy_indices=(4, 15),
        symptom_summary="test_step_zero_rejected fails: cron '*/0' does not raise ValueError.",
        test_file="tests/test_cron.py",
        module_file="pkg/cron.py",
        good_code='''def expand_minute_field(expr: str) -> list[int]:
    if expr.startswith("*/"):
        step = int(expr[2:])
        if step <= 0:
            raise ValueError("step must be positive")
        return list(range(0, 60, step))
    return [int(expr)]
''',
        bug_code='''def expand_minute_field(expr: str) -> list[int]:
    if expr.startswith("*/"):
        step = int(expr[2:])
        if step < 0:
            raise ValueError("step must be positive")
        return list(range(0, 60, step or 1))
    return [int(expr)]
''',
        decoy_messages=(
            "fix(cron): add step bounds table to parser docs",
            "chore(cron): document minute range validation rules",
        ),
        bug_message="refactor(cron): guard zero division fallback in range step",
        test_code='''import pytest
from pkg.cron import expand_minute_field

def test_step_fifteen():
    assert expand_minute_field("*/15") == [0, 15, 30, 45]

def test_step_zero_rejected():
    with pytest.raises(ValueError):
        expand_minute_field("*/0")
''',
    ),
    RepoSpec(
        name="11-csv-quoted-comma",
        split="holdout",
        bug_idx=8,
        decoy_indices=(13, 16),
        symptom_summary="test_escaped_quote fails: doubled quotes inside quoted CSV cell collapse incorrectly.",
        test_file="tests/test_csv.py",
        module_file="pkg/csvparse.py",
        good_code='''import csv, io

def parse_row(line: str) -> list[str]:
    return next(csv.reader(io.StringIO(line)))
''',
        bug_code='''def parse_row(line: str) -> list[str]:
    return [cell.strip().strip('"') for cell in line.split(",")]
''',
        decoy_messages=(
            "fix(csv): document quoted comma handling specs",
            "perf(csv): add benchmark notes for row tokenization",
        ),
        bug_message="refactor(csv): remove stdlib reader overhead for single line",
        test_code='''from pkg.csvparse import parse_row

def test_plain_row():
    assert parse_row("a,b,c") == ["a", "b", "c"]

def test_escaped_quote():
    assert parse_row('"hello, ""world""",ok') == ['hello, "world"', "ok"]
''',
    ),
    RepoSpec(
        name="12-md-table-pipe",
        split="holdout",
        bug_idx=12,
        decoy_indices=(5, 16),
        symptom_summary="test_escape_pipe fails: literal '|' in cell value breaks markdown table column alignment.",
        test_file="tests/test_mdtable.py",
        module_file="pkg/mdtable.py",
        good_code='''def render_row(cells: list[str]) -> str:
    escaped = [c.replace("|", "\\\\|") for c in cells]
    return "| " + " | ".join(escaped) + " |"
''',
        bug_code='''def render_row(cells: list[str]) -> str:
    return "| " + " | ".join(cells) + " |"
''',
        decoy_messages=(
            "fix(mdtable): update markdown pipe column alignment guide",
            "docs(mdtable): clarify separator row formatting",
        ),
        bug_message="chore(mdtable): simplify string join in row renderer",
        test_code='''from pkg.mdtable import render_row

def test_plain_cells():
    assert render_row(["a", "b"]) == "| a | b |"

def test_escape_pipe():
    assert render_row(["x|y", "z"]) == "| x\\\\|y | z |"
''',
    ),
]


_NOISE_COMMIT_TEMPLATES = [
    ("docs: add module overview section", "README.md", "\n## Overview\nDeterministic test fixture repository.\n"),
    ("chore: add changelog header", "CHANGELOG.md", "# Changelog\n\n- 0.1.0 Initial release\n"),
    ("docs: expand usage example", "README.md", "\n```python\n# Usage documented in tests/\n```\n"),
    ("chore: add editorconfig defaults", ".editorconfig", "root = true\n[*]\nindent_size = 4\n"),
    ("docs: document test execution command", "README.md", "\nRun `pytest -q` to verify invariants.\n"),
    ("chore: record architecture note", "NOTES.md", "Keep core helpers deterministic and pure.\n"),
    ("docs: clarify benchmark scope", "NOTES.md", "All public APIs preserve strict boundary contracts.\n"),
    ("chore: bump patch version metadata", "VERSION", "0.1.1\n"),
    ("docs: add troubleshooting checklist", "README.md", "\nCheck boundary conditions on edge inputs.\n"),
    ("chore: update maintenance schedule", "NOTES.md", "Reviewed quarterly for deterministic test coverage.\n"),
    ("chore: bump minor version metadata", "VERSION", "0.1.2\n"),
    ("docs: add API stability notice", "README.md", "\nPublic function signatures are frozen.\n"),
    ("chore: record release checksum note", "CHANGELOG.md", "- 0.1.2 Routine maintenance updates\n"),
    ("chore: prepare release candidate tag notes", "CHANGELOG.md", "- 0.1.3 Release candidate notes\n"),
    ("docs: finalize release checklist", "CHANGELOG.md", "- 0.1.4 Final release notes\n"),
]


def _git(repo_dir: Path, *args: str, env_extra: dict[str, str] | None = None) -> str:
    env = {
        "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        "GIT_AUTHOR_NAME": "BlameShift Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.invalid",
        "GIT_COMMITTER_NAME": "BlameShift Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.invalid",
    }
    if env_extra:
        env.update(env_extra)
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_dir,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def materialize_repo(spec: RepoSpec, dest_dir: Path) -> dict[str, object]:
    """Create a deterministic 18-commit Git repository and return ground-truth metadata."""
    if dest_dir.exists():
        import shutil
        shutil.rmtree(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    _git(dest_dir, "init", "-b", "main")

    (dest_dir / "pkg").mkdir(parents=True, exist_ok=True)
    (dest_dir / "tests").mkdir(parents=True, exist_ok=True)
    (dest_dir / "pkg" / "__init__.py").write_text("", encoding="utf-8")
    (dest_dir / "README.md").write_text(f"# {spec.name}\n", encoding="utf-8")
    (dest_dir / spec.module_file).write_text(spec.good_code, encoding="utf-8")
    (dest_dir / spec.test_file).write_text(spec.test_code, encoding="utf-8")

    commits: list[dict[str, str]] = []
    base_ts = 1735000000

    def do_commit(idx: int, msg: str) -> None:
        ts = f"{base_ts + idx * 3600} +0000"
        _git(dest_dir, "add", "-A")
        _git(
            dest_dir,
            "commit",
            "-m",
            msg,
            env_extra={"GIT_AUTHOR_DATE": ts, "GIT_COMMITTER_DATE": ts},
        )
        sha = _git(dest_dir, "rev-parse", "HEAD")
        commits.append({"idx": str(idx), "sha": sha, "short": sha[:8], "subject": msg})

    do_commit(0, f"feat: initial working implementation of {spec.name}")

    noise_iter = iter(_NOISE_COMMIT_TEMPLATES)
    decoy_map = {
        spec.decoy_indices[0]: spec.decoy_messages[0],
        spec.decoy_indices[1]: spec.decoy_messages[1],
    }

    for idx in range(1, 18):
        if idx == spec.bug_idx:
            (dest_dir / spec.module_file).write_text(spec.bug_code, encoding="utf-8")
            do_commit(idx, spec.bug_message)
        elif idx in decoy_map:
            # Plausible non-breaking code helper refactor in the same module (tests remain unaffected)
            cur_code = (dest_dir / spec.module_file).read_text(encoding="utf-8")
            helper_block = (
                f"\n\ndef _diagnostics_boundary_snapshot_{idx}(threshold: float = 0.0) -> dict[str, object]:\n"
                f'    """Diagnostic helper for boundary telemetry check #{idx}."""\n'
                f'    return {{"strict_boundary": threshold > 0.0, "revision": {idx}, "fallback_clamp": True}}\n'
            )
            (dest_dir / spec.module_file).write_text(cur_code + helper_block, encoding="utf-8")
            do_commit(idx, decoy_map[idx])
        else:
            msg, fname, content = next(noise_iter)
            p = dest_dir / fname
            existing = p.read_text(encoding="utf-8") if p.exists() else ""
            p.write_text(existing + content, encoding="utf-8")
            do_commit(idx, msg)

    bug_sha = commits[spec.bug_idx]["sha"]
    parent_sha = commits[spec.bug_idx - 1]["sha"]
    return {
        "name": spec.name,
        "split": spec.split,
        "path": str(dest_dir),
        "bug_idx": spec.bug_idx,
        "bug_sha": bug_sha,
        "parent_sha": parent_sha,
        "decoy_shas": [commits[i]["sha"] for i in spec.decoy_indices],
        "head_sha": commits[-1]["sha"],
        "base_sha": commits[0]["sha"],
        "symptom": spec.symptom_summary,
        "commits": commits,
    }


def get_repo_spec(name: str) -> RepoSpec:
    for s in REPO_SPECS:
        if s.name == name:
            return s
    raise KeyError(f"Unknown repo spec: {name}")
