#!/usr/bin/env python3
"""
generate_logs_ui.py — Agent Logs HTML UI generator (v13)

Generates a self-contained HTML dashboard from pipeline observability data.
Open the output in VS Code via "Simple Browser: Show" or any browser.

Implements Improvement #13: Agent Logs UI with:
  - Live agent timeline (status, success/fail, cost, retry count)
  - Per-agent failure reason display
  - Confidence trend chart (from state history)
  - Inline fix suggestions from last critic/reviewer feedback
  - Subtask completion tracker from planner output
  - Auto-refresh every 5s when pipeline is running

Usage:
    python3 scripts/generate_logs_ui.py              # generates logs/dashboard.html
    python3 scripts/generate_logs_ui.py --watch      # regenerates every 3s
"""
from __future__ import annotations
import argparse, json, time
from pathlib import Path
from datetime import datetime, timezone

LOGS_DIR       = Path("logs")
STATE_FILE     = Path("agent-state.json")
METRICS_DIR    = Path("observability")
OUTPUT_FILE    = LOGS_DIR / "dashboard.html"


def _load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text())
    except Exception:
        return {}


def _load_metrics() -> list[dict]:
    runs: list[dict] = []
    if METRICS_DIR.exists():
        for f in sorted(METRICS_DIR.glob("*.json")):
            try:
                data = json.loads(f.read_text())
                runs.extend(data.get("runs", []))
            except Exception:
                pass
    return runs


def _status_icon(success: bool | None) -> str:
    if success is True:  return "✅"
    if success is False: return "❌"
    return "⏳"


def _confidence_colour(conf: float) -> str:
    if conf >= 0.7: return "#22c55e"
    if conf >= 0.4: return "#f59e0b"
    return "#ef4444"


def generate_dashboard(state: dict, runs: list[dict]) -> str:
    ticket_id   = state.get("ticket_id", "—")
    status      = state.get("status", "—")
    iteration   = state.get("iteration", 0)
    history     = state.get("history", [])
    subtasks    = state.get("subtasks", [])
    risks       = state.get("risks", [])
    feedback    = state.get("critic_feedback", []) + state.get("reviewer_feedback", [])
    exec_strat  = state.get("execution_strategy", "")
    generated   = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

    # ── Agent timeline rows ───────────────────────────────────
    agent_rows = ""
    for r in runs[-30:]:
        icon    = _status_icon(r.get("success"))
        reason  = r.get("failure_reason", "")
        retries = r.get("retry_count", 0)
        elapsed = r.get("elapsed_sec", 0)
        cost    = r.get("cost", 0)
        ts      = r.get("timestamp","")[:19].replace("T"," ")
        reason_cell = f'<span class="reason">{reason[:70]}</span>' if reason else "—"
        retry_badge = f'<span class="badge retry">{retries}x</span>' if retries else ""
        agent_rows += (
            f"<tr>"
            f"<td>{ts}</td>"
            f"<td><code>@{r.get('agent','?')}</code></td>"
            f"<td class='center'>{icon}</td>"
            f"<td class='right'>{elapsed:.1f}s</td>"
            f"<td class='right'>${cost:.4f}</td>"
            f"<td class='right'>{retry_badge}</td>"
            f"<td>{reason_cell}</td>"
            f"</tr>\n"
        )

    # ── Confidence history chart data ─────────────────────────
    conf_points = ""
    if history:
        max_step = max(h.get("step",1) for h in history)
        for h in history:
            step = h.get("step", 1)
            conf = h.get("confidence", 1.0)
            x    = round((step / max(max_step,1)) * 580)
            y    = round((1.0 - conf) * 100)   # invert: low conf = high y
            col  = _confidence_colour(conf)
            conf_points += f'<circle cx="{x+10}" cy="{y+10}" r="4" fill="{col}" title="step {step}: {conf:.2f}"/>\n'
            if len(history) > 1:
                conf_points += f'<text x="{x+10}" y="{y+6}" font-size="8" fill="{col}">{conf:.1f}</text>\n'

    # ── Confidence polyline ───────────────────────────────────
    if history:
        pts_list = []
        max_step = max(h.get("step",1) for h in history)
        for h in sorted(history, key=lambda h: h.get("step",0)):
            step = h.get("step", 1)
            conf = h.get("confidence", 1.0)
            x    = round((step / max(max_step,1)) * 580) + 10
            y    = round((1.0 - conf) * 100) + 10
            pts_list.append(f"{x},{y}")
        conf_line = f'<polyline points="{" ".join(pts_list)}" fill="none" stroke="#6366f1" stroke-width="1.5"/>'
    else:
        conf_line = ""

    # ── Subtask tracker ───────────────────────────────────────
    subtask_rows = ""
    for st in subtasks[:15]:
        done  = st.get("done", False)
        risk  = st.get("risk", "low")
        risk_col = {"high":"#ef4444","medium":"#f59e0b","low":"#22c55e"}.get(risk,"#6b7280")
        check = "☑" if done else "☐"
        subtask_rows += (
            f"<tr>"
            f"<td class='center'>{check}</td>"
            f"<td><code>{st.get('id','?')}</code></td>"
            f"<td>{st.get('description','')[:80]}</td>"
            f"<td class='center'><span style='color:{risk_col}'>{risk}</span></td>"
            f"</tr>\n"
        )
    if not subtask_rows:
        subtask_rows = "<tr><td colspan='4' class='center muted'>Planner not yet run</td></tr>"

    # ── Inline fix suggestions ────────────────────────────────
    fix_items = ""
    for i, fb in enumerate(feedback[:10], 1):
        fix_items += f'<li class="fix-item"><span class="fix-num">{i}</span>{fb}</li>\n'
    if not fix_items:
        fix_items = '<li class="muted">No pending feedback</li>'

    # ── Risk summary ──────────────────────────────────────────
    risk_items = ""
    for r in risks[:5]:
        sev = r.get("severity","low")
        col = {"high":"#ef4444","medium":"#f59e0b","low":"#22c55e"}.get(sev,"#6b7280")
        risk_items += (
            f'<div class="risk-item">'
            f'<span class="risk-sev" style="color:{col}">[{sev.upper()}]</span> '
            f'{r.get("description","")} '
            f'<em class="muted">→ {r.get("mitigation","")}</em>'
            f'</div>\n'
        )
    if not risk_items:
        risk_items = '<div class="muted">No risks identified</div>'

    # ── Status colour ─────────────────────────────────────────
    status_col = {
        "PR_READY":"#22c55e","DONE":"#22c55e","REJECTED":"#ef4444",
        "ESCALATED":"#dc2626","AWAITING_CRITIC":"#f59e0b","AWAITING_REVIEW":"#3b82f6",
    }.get(status, "#6366f1")

    total_cost = sum(r.get("cost",0) for r in runs)
    total_time = sum(r.get("elapsed_sec",0) for r in runs)
    last_conf  = history[-1].get("confidence",1.0) if history else 1.0

    html = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta http-equiv="refresh" content="5">
<title>SDLC Swarm — {ticket_id}</title>
<style>
  :root {{
    --bg: #0f172a; --surface: #1e293b; --border: #334155;
    --text: #e2e8f0; --muted: #64748b; --accent: #6366f1;
  }}
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{ background: var(--bg); color: var(--text); font-family: 'Segoe UI', system-ui, sans-serif;
          font-size: 13px; padding: 20px; }}
  h1 {{ font-size: 20px; margin-bottom: 4px; color: #f1f5f9; }}
  h2 {{ font-size: 14px; color: #94a3b8; margin: 20px 0 8px; text-transform: uppercase;
        letter-spacing: 0.05em; border-bottom: 1px solid var(--border); padding-bottom: 4px; }}
  .header {{ display: flex; align-items: center; gap: 16px; margin-bottom: 20px;
             padding: 16px; background: var(--surface); border-radius: 8px;
             border: 1px solid var(--border); }}
  .badge {{ display: inline-block; padding: 2px 8px; border-radius: 12px;
            font-size: 11px; font-weight: 600; }}
  .status-badge {{ background: {status_col}22; color: {status_col}; border: 1px solid {status_col}44; }}
  .retry {{ background: #f59e0b22; color: #f59e0b; }}
  .meta {{ color: var(--muted); font-size: 11px; }}
  .grid {{ display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }}
  .card {{ background: var(--surface); border: 1px solid var(--border); border-radius: 8px; padding: 16px; }}
  .card.full {{ grid-column: 1 / -1; }}
  table {{ width: 100%; border-collapse: collapse; }}
  th {{ text-align: left; color: var(--muted); font-size: 11px; text-transform: uppercase;
        padding: 6px 8px; border-bottom: 1px solid var(--border); }}
  td {{ padding: 6px 8px; border-bottom: 1px solid #1e293b; vertical-align: top; }}
  tr:last-child td {{ border-bottom: none; }}
  tr:hover td {{ background: #1e293b88; }}
  .center {{ text-align: center; }}
  .right {{ text-align: right; }}
  .muted {{ color: var(--muted); font-style: italic; }}
  code {{ background: #0f172a; padding: 1px 5px; border-radius: 3px;
          font-size: 11px; color: #a5f3fc; }}
  .reason {{ color: #f87171; font-size: 11px; }}
  .stat {{ text-align: center; }}
  .stat .val {{ font-size: 24px; font-weight: 700; color: #f1f5f9; }}
  .stat .lbl {{ font-size: 11px; color: var(--muted); margin-top: 2px; }}
  .stats-row {{ display: flex; gap: 16px; }}
  .stats-row .stat {{ flex: 1; background: var(--surface);
                      border: 1px solid var(--border); border-radius: 8px; padding: 12px; }}
  .conf-chart {{ background: #0f172a; border-radius: 6px; padding: 8px; margin-top: 8px; }}
  .fix-item {{ padding: 6px 0; border-bottom: 1px solid var(--border); display: flex; gap: 8px; }}
  .fix-item:last-child {{ border-bottom: none; }}
  .fix-num {{ background: #ef444422; color: #f87171; border-radius: 50%;
              width: 20px; height: 20px; display: flex; align-items: center;
              justify-content: center; font-size: 10px; font-weight: 700; flex-shrink: 0; }}
  .risk-item {{ padding: 5px 0; border-bottom: 1px solid var(--border); }}
  .risk-sev {{ font-weight: 700; font-size: 10px; }}
  ul {{ list-style: none; }}
  .strategy {{ background: #0f172a; border-radius: 6px; padding: 12px;
               font-size: 12px; line-height: 1.6; color: #cbd5e1; }}
  .footer {{ margin-top: 20px; text-align: center; color: var(--muted); font-size: 10px; }}
</style>
</head>
<body>
<div class="header">
  <div>
    <h1>🤖 SDLC Swarm — {ticket_id}</h1>
    <div class="meta">{state.get('summary','')[:100]}</div>
  </div>
  <div style="margin-left:auto;text-align:right">
    <span class="badge status-badge">{status}</span>
    <div class="meta" style="margin-top:4px">iter {iteration} · generated {generated}</div>
  </div>
</div>

<div class="stats-row">
  <div class="stat"><div class="val">{len(runs)}</div><div class="lbl">Agent Runs</div></div>
  <div class="stat"><div class="val">{sum(1 for r in runs if r.get('success'))}</div><div class="lbl">Successes</div></div>
  <div class="stat"><div class="val">${total_cost:.3f}</div><div class="lbl">Total Cost</div></div>
  <div class="stat"><div class="val">{total_time:.0f}s</div><div class="lbl">Total Time</div></div>
  <div class="stat"><div class="val" style="color:{_confidence_colour(last_conf)}">{last_conf:.2f}</div><div class="lbl">Confidence</div></div>
</div>

<div class="grid" style="margin-top:16px">

  <div class="card full">
    <h2>Agent Timeline</h2>
    <table>
      <thead><tr>
        <th>Time</th><th>Agent</th><th class="center">OK</th>
        <th class="right">Time</th><th class="right">Cost</th>
        <th class="right">Retries</th><th>Failure Reason</th>
      </tr></thead>
      <tbody>{agent_rows or "<tr><td colspan='7' class='center muted'>No runs yet</td></tr>"}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>Confidence Trend</h2>
    <div class="conf-chart">
      <svg width="600" height="120" viewBox="0 0 600 120">
        <line x1="10" y1="10" x2="10" y2="110" stroke="#334155" stroke-width="1"/>
        <line x1="10" y1="110" x2="590" y2="110" stroke="#334155" stroke-width="1"/>
        <text x="2" y="14" font-size="8" fill="#64748b">1.0</text>
        <text x="2" y="64" font-size="8" fill="#64748b">0.5</text>
        <text x="2" y="114" font-size="8" fill="#64748b">0.0</text>
        <line x1="10" y1="60" x2="590" y2="60" stroke="#1e293b" stroke-width="1" stroke-dasharray="4"/>
        {conf_line}
        {conf_points}
      </svg>
    </div>
  </div>

  <div class="card">
    <h2>🔧 Inline Fix Suggestions</h2>
    <ul>{fix_items}</ul>
  </div>

  <div class="card">
    <h2>📋 Subtask Tracker</h2>
    <table>
      <thead><tr><th class="center"></th><th>ID</th><th>Description</th><th class="center">Risk</th></tr></thead>
      <tbody>{subtask_rows}</tbody>
    </table>
  </div>

  <div class="card">
    <h2>⚠️ Risks</h2>
    {risk_items}
  </div>

  {'<div class="card"><h2>🗺️ Execution Strategy</h2><div class="strategy">' + exec_strat + '</div></div>' if exec_strat else ''}

</div>

<div class="footer">SDLC Swarm v13 · Auto-refreshes every 5s · {generated}</div>
</body>
</html>"""
    return html


def main() -> None:
    parser = argparse.ArgumentParser(description="Generate SDLC Swarm dashboard")
    parser.add_argument("--watch", action="store_true", help="Regenerate every 3s")
    parser.add_argument("--out", default=str(OUTPUT_FILE), help="Output HTML path")
    args = parser.parse_args()

    LOGS_DIR.mkdir(exist_ok=True)
    out_path = Path(args.out)

    while True:
        state = _load_state()
        runs  = _load_metrics()
        html  = generate_dashboard(state, runs)
        out_path.write_text(html, encoding="utf-8")
        print(f"Dashboard written → {out_path}  ({len(runs)} runs, status={state.get('status','?')})")
        if not args.watch:
            break
        time.sleep(3)


if __name__ == "__main__":
    main()
