#!/usr/bin/env python3
"""
observability.py — Pipeline cost tracking and metrics (Improvement #6)

Tracks per-agent runtime, estimated model cost, success/failure rates.
Run standalone: python3 scripts/observability.py

Usage:
    from observability import PipelineObserver
    obs = PipelineObserver("PROJ-123")
    obs.record_agent_run("coder", attempt=1, success=True, elapsed_sec=45.0)
    obs.print_dashboard()
"""
from __future__ import annotations
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

METRICS_DIR  = Path("observability")
METRICS_FILE = METRICS_DIR / "pipeline_metrics.json"

# USD per 1M tokens (input, output) — update when Anthropic changes pricing
MODEL_COST: dict[str, tuple[float,float]] = {
    "claude-sonnet-4-5": (3.00, 15.00),
    "claude-opus-4-5":   (15.00, 75.00),
    "gpt-4o":            (5.00,  15.00),
    "gpt-4-turbo":       (10.00, 30.00),
}
# Rough avg tokens per agent call (used for cost estimation when real usage unavailable)
AGENT_TOKENS: dict[str, tuple[int,int]] = {
    "orchestrator": (2000, 1000), "architect": (8000, 4000),
    "coder":        (10000,6000), "critic":    (6000, 2000),
    "reviewer":     (8000, 3000), "github":    (2000, 1000),
    "tester":       (5000, 3000), "deploy":    (3000, 1500),
}
AGENT_MODELS: dict[str, str] = {
    "orchestrator": "claude-sonnet-4-5", "architect": "claude-opus-4-5",
    "coder":        "claude-sonnet-4-5", "critic":    "claude-sonnet-4-5",
    "reviewer":     "claude-opus-4-5",   "github":    "claude-sonnet-4-5",
    "tester":       "claude-sonnet-4-5", "deploy":    "claude-sonnet-4-5",
}


import sys as _sys
import threading as _threading

class StreamingProgress:
    """
    Real-time streaming progress reporter.
    Writes live status to stderr so stdout stays clean for JSON/logs.
    Uses ANSI escape codes for in-place line updates in terminals.

    Implements improvement #8 (Observability) and #12 (Streaming logs).

    Usage:
        progress = StreamingProgress(ticket_id="PROJ-123")
        progress.start()
        progress.update("coder", "generating code...", pct=30)
        progress.agent_done("coder", success=True, elapsed=12.4, cost=0.0045)
        progress.finish("PR_READY")
    """

    _ANSI_CLEAR = "\r\033[K"
    _AGENTS_ORDER = ["planner","architect","coder","debugger","formatter",
                     "tester","critic","security","reviewer","github"]

    def __init__(self, ticket_id: str, use_ansi: bool | None = None) -> None:
        self.ticket_id  = ticket_id
        self.use_ansi   = _sys.stderr.isatty() if use_ansi is None else use_ansi
        self._lock      = _threading.Lock()
        self._completed: list[dict] = []   # {agent, success, elapsed, cost}
        self._current:   str        = ""

    def start(self) -> None:
        self._emit(f"\n🚀 Pipeline starting — {self.ticket_id}\n")

    def update(self, agent: str, message: str, pct: int = 0) -> None:
        """Write an in-place progress line for the currently running agent."""
        bar   = self._bar(pct)
        line  = f"  ⚙️  @{agent:<12} {bar} {message}"
        with self._lock:
            self._current = line
            if self.use_ansi:
                _sys.stderr.write(f"{self._ANSI_CLEAR}{line}")
                _sys.stderr.flush()
            else:
                _sys.stderr.write(f"  [{self.ticket_id}] @{agent}: {message}\n")

    def agent_done(self, agent: str, success: bool, elapsed: float, cost: float = 0.0) -> None:
        """Print a finalised result line for a completed agent."""
        icon  = "✅" if success else "❌"
        entry = {"agent": agent, "success": success, "elapsed": elapsed, "cost": cost}
        with self._lock:
            self._completed.append(entry)
            line = f"  {icon} @{agent:<12} {elapsed:>6.1f}s  ${cost:.5f}"
            if self.use_ansi:
                _sys.stderr.write(f"{self._ANSI_CLEAR}{line}\n")
            else:
                _sys.stderr.write(f"{line}\n")
            _sys.stderr.flush()

    def finish(self, final_status: str) -> None:
        """Print pipeline summary bar."""
        total_cost    = sum(e["cost"] for e in self._completed)
        total_elapsed = sum(e["elapsed"] for e in self._completed)
        success_count = sum(1 for e in self._completed if e["success"])
        total         = len(self._completed)
        icon          = "🎉" if final_status in ("PR_READY","DONE") else "⚠️"
        with self._lock:
            if self.use_ansi:
                _sys.stderr.write(self._ANSI_CLEAR)
            msg = (
                f"\n{icon} Pipeline {final_status} — {self.ticket_id}\n"
                f"  Agents: {success_count}/{total} succeeded  |  "
                f"Time: {total_elapsed:.0f}s ({total_elapsed/60:.1f}min)  |  "
                f"Cost: ${total_cost:.4f}\n"
            )
            _sys.stderr.write(msg)
            _sys.stderr.flush()

    @staticmethod
    def _bar(pct: int, width: int = 15) -> str:
        filled = int(width * max(0, min(100, pct)) / 100)
        return f"[{'█'*filled}{'░'*(width-filled)}] {pct:>3}%"


class PipelineObserver:
    def __init__(self, ticket_id: str) -> None:
        self.ticket_id  = ticket_id
        self.runs:   list[dict[str,Any]] = []
        self.events: list[dict[str,Any]] = []
        self.progress   = StreamingProgress(ticket_id)
        METRICS_DIR.mkdir(exist_ok=True)

    def record_start(self, state: dict) -> None:
        self.progress.start()
        self._event("pipeline_start", {"ticket_type": state.get("ticket_type"),
                                        "ac_count": len(state.get("acceptance_criteria",[]))})

    def record_agent_run(self, agent: str, attempt: int, success: bool, elapsed_sec: float) -> None:
        model = AGENT_MODELS.get(agent,"claude-sonnet-4-6")
        it, ot = AGENT_TOKENS.get(agent,(3000,1500))
        ir, or_ = MODEL_COST.get(model,(3.00,15.00))
        cost = (it * ir + ot * or_) / 1_000_000
        run  = {"agent":agent,"attempt":attempt,"success":success,
                "elapsed_sec":round(elapsed_sec,2),"model":model,
                "cost_usd":round(cost,5),"timestamp":_now()}
        self.runs.append(run)
        self._event("agent_run", run)
        self.progress.agent_done(agent, success, elapsed_sec, cost)
        print(f"  📊 {'✅' if success else '❌'} @{agent} — {elapsed_sec:.1f}s | ${cost:.4f} | attempt {attempt}")

    def record_success(self, state: dict, elapsed: float) -> None:
        self.progress.finish(state.get('status','PR_READY'))
        self._event("pipeline_success", {"elapsed_sec":round(elapsed,2),
            "iterations":state.get("iteration",0)+1,
            "total_cost":round(sum(r["cost_usd"] for r in self.runs),4),
            "pr_url":state.get("pr_url")})
        self._persist(state,"SUCCESS")

    def record_failure(self, agent: str, reason: str) -> None:
        self._event("agent_failure", {"agent":agent,"reason":reason})

    def record_escalation(self, state: dict) -> None:
        self.progress.finish('ESCALATED')
        self._event("pipeline_escalation", {"iteration":state.get("iteration"),
            "pending":len(state.get("reviewer_feedback",[])+state.get("critic_feedback",[]))})
        self._persist(state,"ESCALATED")

    def print_dashboard(self) -> None:
        if not self.runs: return
        total_cost    = sum(r["cost_usd"] for r in self.runs)
        total_elapsed = sum(r["elapsed_sec"] for r in self.runs)
        successes     = sum(1 for r in self.runs if r["success"])
        print("\n" + "─"*55)
        print(f"  📊 Pipeline Metrics — {self.ticket_id}")
        print("─"*55)
        print(f"  Runs:  {len(self.runs)}  ({successes}✅  {len(self.runs)-successes}❌)")
        print(f"  Time:  {total_elapsed:.0f}s  ({total_elapsed/60:.1f} min)")
        print(f"  Cost:  ${total_cost:.4f}")
        print(f"\n  {'Agent':<14} {'Model':<22} {'Time':>6}  {'Cost':>8}  {'Try':>4}")
        print(f"  {'─'*14} {'─'*22} {'─'*6}  {'─'*8}  {'─'*4}")
        for r in self.runs:
            print(f"  {r['agent']:<14} {r['model']:<22} {r['elapsed_sec']:>5.1f}s  ${r['cost_usd']:>7.5f}  {r['attempt']:>4}")
        print("─"*55)

    def save_report(self) -> Path:
        p = METRICS_DIR / f"{self.ticket_id}-{_now()[:10]}.json"
        p.write_text(json.dumps({
            "ticket_id":self.ticket_id,"generated":_now(),"runs":self.runs,"events":self.events,
            "summary":{"total_runs":len(self.runs),
                       "total_cost":round(sum(r["cost_usd"] for r in self.runs),4),
                       "total_elapsed":round(sum(r["elapsed_sec"] for r in self.runs),2)}
        }, indent=2))
        print(f"  📄 Metrics: {p}")
        return p

    @staticmethod
    def load_aggregate() -> dict[str,Any]:
        if not METRICS_DIR.exists(): return {"message":"No metrics yet"}
        runs: list[dict] = []
        for f in METRICS_DIR.glob("*.json"):
            try: runs.extend(json.loads(f.read_text()).get("runs",[]))
            except Exception: pass
        if not runs: return {"message":"No metrics yet"}
        by: dict[str,list] = {}
        for r in runs: by.setdefault(r["agent"],[]).append(r)
        return {"total_runs":len(runs),"total_cost":round(sum(r["cost_usd"] for r in runs),4),
                "by_agent":{a:{"runs":len(v),"success_rate":round(sum(1 for r in v if r["success"])/len(v),2),
                               "avg_elapsed":round(sum(r["elapsed_sec"] for r in v)/len(v),1),
                               "total_cost":round(sum(r["cost_usd"] for r in v),4)}
                             for a,v in by.items()}}

    def _event(self, t: str, d: dict) -> None:
        self.events.append({"type":t,"time":_now(),**d})

    def _persist(self, state: dict, outcome: str) -> None:
        existing: list[dict] = []
        if METRICS_FILE.exists():
            try: existing = json.loads(METRICS_FILE.read_text())
            except Exception: pass
        existing.append({"ticket_id":self.ticket_id,"outcome":outcome,"timestamp":_now(),
                         "ticket_type":state.get("ticket_type"),
                         "iterations":state.get("iteration",0)+1,
                         "total_cost":round(sum(r["cost_usd"] for r in self.runs),4)})
        METRICS_FILE.write_text(json.dumps(existing, indent=2))

def _now() -> str: return datetime.now(timezone.utc).isoformat()

if __name__ == "__main__":
    agg = PipelineObserver.load_aggregate()
    print("\n📊 Aggregate Metrics"); print("─"*55)
    if "message" in agg:
        print(f"  {agg['message']}")
    else:
        print(f"  Total runs: {agg['total_runs']}  |  Total cost: ${agg['total_cost']:.4f}")
        print(f"\n  {'Agent':<14} {'Runs':>5} {'Success':>8} {'Avg Time':>9} {'Cost':>8}")
        for a, s in agg.get("by_agent",{}).items():
            total_retries = sum(r.get("retry_count",0) for r in v)
            print(f"  {a:<14} {s['runs']:>5} {s['success_rate']:>8.0%} {s['avg_elapsed']:>8.1f}s {total_retries:>8} ${s['total_cost']:>7.4f}")
            if a in failure_reasons:
                for reason in failure_reasons[a][:2]:  # show up to 2 failure reasons
                    print(f"    {" "*14}↳ failed: {reason[:60]}")
    print("─"*55)
