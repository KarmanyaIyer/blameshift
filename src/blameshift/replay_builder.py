"""Build standalone zero-login interactive Trace Waterfall + Conversations Replay HTML."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

from blameshift.audit import _unwrap_attr, load_spans_from_jsonl


def _compact_trace_spans(jsonl_path: Path, version: str, model_key: str) -> list[dict[str, Any]]:
    _, spans = load_spans_from_jsonl(jsonl_path)
    out = []
    if not spans:
        return out
    t0 = min(float(s.get("start_timestamp") or 0.0) for s in spans)
    for s in sorted(spans, key=lambda x: float(x.get("start_timestamp") or 0.0)):
        attrs = s.get("attributes") or {}
        op, _ = _unwrap_attr(attrs.get("sentry.op", s.get("op")))
        st_raw = float(s.get("start_timestamp") or t0)
        et_raw = float(s.get("end_timestamp") or s.get("timestamp") or st_raw)
        st = round((st_raw - t0) * 1000.0, 1)
        et = round((et_raw - t0) * 1000.0, 1)
        status = str(s.get("status") or "ok")
        is_err_attr, _ = _unwrap_attr(attrs.get("mcp.tool.result.is_error"))
        res_text, _ = _unwrap_attr(attrs.get("gen_ai.tool.call.result"))
        green_washed = (
            version == "v1"
            and op == "mcp.server"
            and status == "ok"
            and is_err_attr is None
            and isinstance(res_text, str)
            and ('"error":' in res_text or "INVALID_REF" in res_text)
        )
        in_tok, _ = _unwrap_attr(attrs.get("gen_ai.usage.input_tokens"))
        out_tok, _ = _unwrap_attr(attrs.get("gen_ai.usage.output_tokens"))
        cost_usd, _ = _unwrap_attr(attrs.get("blameshift.shadow_cost_usd"))
        conv_id, _ = _unwrap_attr(attrs.get("gen_ai.conversation.id"))
        desc = str(s.get("description") or s.get("name") or op or "span")
        if op == "gen_ai.chat" and ("<WORKSPACE>" in desc or desc.strip() == "chat"):
            desc = f"chat {model_key}"
        out.append(
            {
                "op": str(op or "span"),
                "role": s.get("_process_role", "agent"),
                "desc": desc,
                "status": status,
                "start_ms": st,
                "dur_ms": max(round(et - st, 1), 0.1),
                "is_error_attr": is_err_attr,
                "green_washed": green_washed,
                "in_tokens": in_tok,
                "out_tokens": out_tok,
                "shadow_cost_usd": cost_usd,
                "conversation_id": conv_id,
            }
        )
    return out


def build_replay_html(bench_dir: Path, out_html: Path) -> None:
    all_runs = json.loads((bench_dir / "all_runs.json").read_text(encoding="utf-8"))
    summary = json.loads((bench_dir / "summary.json").read_text(encoding="utf-8"))
    traces_dir = bench_dir / "traces"

    bundle_runs = []
    for r in all_runs:
        slug = f"{r['model']}__{r['version']}__{r['repo']}"
        spans = _compact_trace_spans(traces_dir / f"{slug}_envelopes.jsonl", r["version"], r["model"])
        bundle_runs.append(
            {
                "model": r["model"],
                "version": r["version"],
                "repo": r["repo"],
                "split": r["split"],
                "outcome": r["outcome"],
                "bug_idx": r["bug_idx"],
                "bug_sha": r["bug_sha"],
                "submitted_sha": r["submitted_sha"],
                "bracket_proven": r["bracket_proven"],
                "duration_s": r["duration_s"],
                "total_tokens": r["total_tokens"],
                "shadow_cost_usd": r["shadow_cost_usd"],
                "tests_run": r["tests_run"],
                "blocked_submits": r["blocked_submits"],
                "invalid_refs": r["invalid_refs"],
                "model_errors": r["model_errors"],
                "conversation_id": r["conversation_id"],
                "trace_id": r["trace_id"],
                "transcript": r["transcript"],
                "spans": spans,
            }
        )

    data_json = json.dumps({"summary": summary, "runs": bundle_runs}, separators=(",", ":"))
    data_json = data_json.replace("</", "<\\/")

    html_doc = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>BlameShift · Sentry Agent Tracing Interactive Replay</title>
<style>
  :root {{
    --bg:#0d1018; --panel:#161b29; --border:#262e45; --text:#edf1fa; --muted:#93a0be;
    --green:#22c55e; --red:#ef4444; --amber:#f59e0b; --purple:#8b5cf6; --cyan:#06b6d4;
  }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif; background:var(--bg); color:var(--text); }}
  header {{ padding:16px 24px; border-bottom:1px solid var(--border); display:flex; flex-wrap:wrap; gap:14px; align-items:center; justify-content:space-between; background:#111521; }}
  header h1 {{ margin:0; font-size:18px; letter-spacing:0.2px; }}
  .controls {{ display:flex; flex-wrap:wrap; gap:10px; align-items:center; }}
  select, button {{ background:var(--panel); color:var(--text); border:1px solid var(--border); padding:7px 10px; border-radius:6px; font-size:13px; }}
  .main {{ padding:18px 24px; max-width:1440px; margin:0 auto; display:grid; gap:18px; }}
  .stats {{ display:grid; grid-template-columns:repeat(auto-fit,minmax(160px,1fr)); gap:10px; }}
  .card {{ background:var(--panel); border:1px solid var(--border); border-radius:8px; padding:12px 14px; }}
  .card .k {{ color:var(--muted); font-size:11px; text-transform:uppercase; letter-spacing:0.6px; }}
  .card .v {{ font-size:20px; font-weight:700; margin-top:4px; font-family:ui-monospace,SFMono-Regular,Menlo,monospace; }}
  .badge {{ display:inline-block; padding:2px 7px; border-radius:999px; font-size:11px; font-weight:700; font-family:ui-monospace,monospace; }}
  .b-ok {{ background:rgba(34,197,94,.18); color:var(--green); }}
  .b-err {{ background:rgba(239,68,68,.18); color:var(--red); }}
  .b-warn {{ background:rgba(245,158,11,.2); color:var(--amber); }}
  .b-info {{ background:rgba(139,92,246,.2); color:#c4b5fd; }}
  .split {{ display:grid; grid-template-columns:1.25fr 1fr; gap:18px; }}
  @media (max-width:980px) {{ .split {{ grid-template-columns:1fr; }} }}
  .wf-row {{ display:grid; grid-template-columns:330px 1fr 72px; gap:10px; align-items:center; padding:4px 0; border-bottom:1px solid rgba(38,46,69,.5); font-size:12px; }}
  .wf-label {{ font-family:ui-monospace,monospace; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }}
  .wf-track {{ position:relative; height:16px; background:#0b0e16; border-radius:3px; overflow:hidden; }}
  .wf-bar {{ position:absolute; top:2px; height:12px; border-radius:2px; min-width:3px; }}
  .wf-dur {{ text-align:right; color:var(--muted); font-family:ui-monospace,monospace; font-size:11px; }}
  .turn {{ border:1px solid var(--border); border-radius:7px; padding:10px 12px; margin-bottom:10px; background:#111521; }}
  .turn.err {{ border-color:rgba(239,68,68,.65); background:rgba(239,68,68,.07); }}
  .turn pre {{ margin:6px 0 0; white-space:pre-wrap; word-break:break-word; font-size:11.5px; color:#cbd5e1; max-height:180px; overflow:auto; }}
</style>
</head>
<body>
<header>
  <div>
    <h1>BlameShift · Sentry 3.1.0 Trace &amp; Conversations Replay</h1>
    <div style="font-size:12px;color:var(--muted);margin-top:2px;">Zero-login standalone explorer · deep-link via <code>?model=&amp;repo=&amp;mode=</code></div>
  </div>
  <div class="controls">
    <a href="./demo.html" style="background:var(--purple);color:#fff;text-decoration:none;padding:7px 11px;border-radius:6px;font-size:13px;font-weight:600;">▶ 1080p Demo</a>
    <a href="https://github.com/KarmanyaIyer/blameshift" style="background:var(--panel);color:var(--text);text-decoration:none;border:1px solid var(--border);padding:7px 11px;border-radius:6px;font-size:13px;">GitHub</a>
    <select id="selModel"></select>
    <select id="selRepo"></select>
    <select id="selMode">
      <option value="v1">v1 (Naive · Stock SDK)</option>
      <option value="v2">v2 (Proof Gate · Fixed SDK)</option>
      <option value="v3">v3 (Bisect State · Fixed SDK)</option>
    </select>
  </div>
</header>
<div class="main">
  <div class="stats" id="stats"></div>
  <div class="split">
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
        <strong>Two-Process Distributed Trace Waterfall</strong>
        <span id="traceMeta" style="font-size:11px;color:var(--muted);font-family:ui-monospace,monospace;"></span>
      </div>
      <div id="waterfall"></div>
    </div>
    <div class="card">
      <div style="display:flex;justify-content:space-between;align-items:center;margin-bottom:10px;">
        <strong>Sentry Conversations Trajectory</strong>
        <span id="convMeta" style="font-size:11px;color:var(--muted);font-family:ui-monospace,monospace;"></span>
      </div>
      <div id="conversation"></div>
    </div>
  </div>
</div>
<script>
const DATA = {data_json};
const runs = DATA.runs;
const models = [...new Set(runs.map(r => r.model))];
const repos = [...new Set(runs.map(r => r.repo))];
const selModel = document.getElementById("selModel");
const selRepo = document.getElementById("selRepo");
const selMode = document.getElementById("selMode");

models.forEach(m => selModel.add(new Option(m, m)));
repos.forEach(r => selRepo.add(new Option(r, r)));

const params = new URLSearchParams(location.search);
if (models.includes("qwen3.5-4b")) selModel.value = "qwen3.5-4b";
if (repos.includes("10-cron-step-bounds")) selRepo.value = "10-cron-step-bounds";
selMode.value = "v1";
if (params.get("model") && models.includes(params.get("model"))) selModel.value = params.get("model");
if (params.get("repo") && repos.includes(params.get("repo"))) selRepo.value = params.get("repo");
if (params.get("mode") && ["v1","v2","v3"].includes(params.get("mode"))) selMode.value = params.get("mode");

function fmtDur(ms) {{
  if (ms >= 1000) return (ms / 1000).toFixed(2) + "s";
  if (ms >= 10) return Math.round(ms) + "ms";
  return ms.toFixed(1) + "ms";
}}

function colorFor(sp) {{
  if (sp.status === "error") return "var(--red)";
  if (sp.green_washed) return "var(--amber)";
  if (sp.op === "gen_ai.invoke_agent") return "var(--purple)";
  if (sp.op === "gen_ai.chat") return "var(--cyan)";
  if (sp.op === "mcp.server") return "var(--green)";
  return "#64748b";
}}

function render() {{
  const m = selModel.value, rp = selRepo.value, md = selMode.value;
  const u = new URL(location.href);
  u.searchParams.set("model", m); u.searchParams.set("repo", rp); u.searchParams.set("mode", md);
  history.replaceState(null, "", u);

  const run = runs.find(r => r.model === m && r.repo === rp && r.version === md) || runs[0];
  const ok = run.outcome === "PROVEN_OK";
  document.getElementById("stats").innerHTML = `
    <div class="card"><div class="k">Outcome</div><div class="v" style="color:${{ok?'var(--green)':'var(--red)'}}">${{run.outcome}}</div></div>
    <div class="card"><div class="k">Submitted vs True Bug</div><div class="v">${{run.submitted_sha || 'NONE'}} / ${{run.bug_sha}}</div></div>
    <div class="card"><div class="k">Total Tokens</div><div class="v">${{run.total_tokens.toLocaleString()}}</div></div>
    <div class="card"><div class="k">Wall Latency</div><div class="v">${{run.duration_s.toFixed(1)}}s</div></div>
    <div class="card"><div class="k">pytest Runs</div><div class="v">${{run.tests_run}}</div></div>
    <div class="card"><div class="k">Blocked / Invalid / Err</div><div class="v">${{run.blocked_submits}} / ${{run.invalid_refs}} / ${{run.model_errors}}</div></div>
  `;
  document.getElementById("traceMeta").textContent = `trace=${{(run.trace_id||'').slice(0,12)}} · ${{run.spans.length}} spans`;
  document.getElementById("convMeta").textContent = run.conversation_id;

  const maxMs = Math.max(...run.spans.map(s => s.start_ms + s.dur_ms), 1);
  document.getElementById("waterfall").innerHTML = run.spans.map(sp => {{
    const left = (sp.start_ms / maxMs * 100).toFixed(2);
    const width = Math.max(sp.dur_ms / maxMs * 100, 0.8).toFixed(2);
    let badge = "";
    if (sp.green_washed) badge = ` <span class="badge b-warn">green-washed!</span>`;
    else if (sp.is_error_attr === true) badge = ` <span class="badge b-err">isError=true</span>`;
    else if (sp.role === "mcp") badge = ` <span class="badge b-info">Process B</span>`;
    return `<div class="wf-row">
      <div class="wf-label" title="${{sp.op}} · ${{sp.desc}}">${{sp.op}}: ${{sp.desc}}${{badge}}</div>
      <div class="wf-track"><div class="wf-bar" style="left:${{left}}%;width:${{width}}%;background:${{colorFor(sp)}}"></div></div>
      <div class="wf-dur">${{fmtDur(sp.dur_ms)}}</div>
    </div>`;
  }}).join("");

  document.getElementById("conversation").innerHTML = run.transcript.map(t => {{
    if (t.type === "model_error") {{
      return `<div class="turn err">
        <div><strong>Step ${{t.step}}</strong> <span class="badge b-err">model_error</span></div>
        <pre>${{(t.error || '') + '\\n' + (t.raw || '')}}</pre>
      </div>`;
    }}
    const errCls = t.is_error ? "err" : "";
    const badge = t.is_error ? (run.version === "v1" ? '<span class="badge b-warn">isError=true (v1 green-washed)</span>' : '<span class="badge b-err">isError=true (RED)</span>') : '<span class="badge b-ok">OK</span>';
    return `<div class="turn ${{errCls}}">
      <div><strong>Step ${{t.step}}</strong> · <code>${{t.tool}}</code> ${{badge}} <span style="float:right;color:var(--muted);font-size:11px;">${{t.in_tokens}}+${{t.out_tokens}} tok</span></div>
      <pre>args: ${{JSON.stringify(t.args)}}\\nresult: ${{JSON.stringify(t.result, null, 2)}}</pre>
    </div>`;
  }}).join("");
}}

selModel.onchange = selRepo.onchange = selMode.onchange = render;
render();
</script>
</body>
</html>"""

    out_html.parent.mkdir(parents=True, exist_ok=True)
    out_html.write_text(html_doc, encoding="utf-8")
    print(f"Wrote standalone replay explorer: {out_html} ({out_html.stat().st_size / 1024:.1f} KB)")


if __name__ == "__main__":
    root = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("runs/benchmark")
    out = Path(sys.argv[2]) if len(sys.argv) > 2 else Path("replay/index.html")
    build_replay_html(root, out)
