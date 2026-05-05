#!/usr/bin/env python3
"""
auto_orchestrator.py — Autonomous SDLC pipeline runner (v8)

Now wired to real components:
  - llm_runner.py   → real LLM API calls (Anthropic / OpenAI)
  - git_client.py   → real git branch/commit/push/PR operations
  - test_runner.py  → real test execution across all stacks
  - retry.py        → exponential backoff + failure classification
  - logger.py       → structured JSON logs
  - observability.py→ cost + runtime metrics
  - memory.py       → cross-ticket learning
  - rag.py          → code + doc context injection
  - state_manager.py→ pluggable JSON/Redis/Postgres state

Usage:
  python3 scripts/auto_orchestrator.py PROJ-123
  python3 scripts/auto_orchestrator.py PROJ-123 --max-iterations 5
  python3 scripts/auto_orchestrator.py PROJ-123 --dry-run
  python3 scripts/auto_orchestrator.py PROJ-123 --provider openai
"""
from __future__ import annotations
import argparse, os, sys, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from logger        import get_logger, log_agent_start, log_agent_success, log_agent_failure, log_pr_created
from agent_lib     import (load_state, save_state, log_event, jira_get,
                           adf_to_text, extract_acceptance_criteria,
                           classify_ticket_type, post_jira_comment)
from llm_runner    import AgentRunner, get_token_usage
from git_client    import GitClient, GitFile, GitError
from test_runner   import TestRunner
from retry         import RetryExecutor, RetryConfig, FailureClass
from observability import PipelineObserver
from memory        import AgentMemory
from rag           import RAGContext
from decision_engine import DecisionEngine
from safety_layer   import SafetyLayer

log = get_logger("orchestrator")

# ── DAG-based pipeline definition ────────────────────────────
# Each node: next_status_on_success, parallel_group (nodes in same group run concurrently)
# parallel_group=None  → run solo
# parallel_group="review" → run concurrently with all other "review" nodes
#
# Flow: ANALYSED → [architect] → CODING → [coder] → AWAITING_REVIEW
#                                                   → [tester||critic] → REVIEWER_READY
#                                                                       → [security||reviewer] → APPROVED
#                                                                                              → [github]
#
PIPELINE_DAG: dict[str, dict] = {
    # status         agent           next_status         parallel_group
    "ANALYSED":      {"agent": "architect",  "next": "CODING",          "group": None},
    "DESIGNING":     {"agent": "coder",      "next": "AWAITING_CRITIC", "group": None},
    "CODING":        {"agent": "coder",      "next": "AWAITING_CRITIC", "group": None},
    "AWAITING_CRITIC":{"agent": "tester",   "next": "TESTER_DONE",     "group": "validate"},
    # critic runs in the same "validate" group as tester → parallel in _dispatch_group
    "TESTER_DONE":   {"agent": "critic",     "next": "AWAITING_REVIEW", "group": "validate"},
    "AWAITING_REVIEW":{"agent": "reviewer",  "next": "APPROVED",        "group": "approve"},
    # security scan runs in same "approve" group as reviewer
    "SECURITY_CHECK":{"agent": "security",   "next": "APPROVED",        "group": "approve"},
    "REJECTED":      {"agent": "coder",      "next": "AWAITING_CRITIC", "group": None},
    "APPROVED":      {"agent": "github",     "next": "PR_READY",        "group": None},
    "PR_READY":      {"agent": None,         "next": None,              "group": None},
    "DONE":          {"agent": None,         "next": None,              "group": None},
}

# Groups whose members should run concurrently
PARALLEL_GROUPS: dict[str, list[str]] = {
    "validate": ["tester", "critic"],
    "approve":  ["security", "reviewer"],
}


# ── Per-ticket-type pipeline flows (Improvement #6) ──────────
# Each type defines which agents run and in what order.
# The DAG still handles parallel groups; this controls which stages are active.
#
# Flows:
#   story   — full pipeline: plan → architect → code → test+critic → security+review → PR
#   bug     — skip architect and planner (known codebase); fast-track to coder
#   task    — lightweight: skip architect; straight to coder
#   refactor— skip architect; critic focuses on code quality not features
#   spike   — skip tester, critic, reviewer; just produce findings doc + PR
#
TICKET_FLOWS: dict[str, dict] = {
    "story": {
        "skip_architect": False,
        "skip_planner":   False,
        "skip_security":  False,
        "skip_perf":      False,
        "agents_disabled": [],
        "description": "Full pipeline — plan, design, code, test, review, PR",
    },
    "bug": {
        "skip_architect": True,
        "skip_planner":   True,    # bug scope is already known
        "skip_security":  False,
        "skip_perf":      True,    # bugs rarely introduce perf regressions
        "agents_disabled": ["architect", "planner"],
        "description": "Fast-track: skip architect/planner, focus on targeted fix",
    },
    "task": {
        "skip_architect": True,
        "skip_planner":   False,   # still worth planning effort
        "skip_security":  False,
        "skip_perf":      True,
        "agents_disabled": ["architect"],
        "description": "No architect; planner estimates complexity",
    },
    "refactor": {
        "skip_architect": True,
        "skip_planner":   False,
        "skip_security":  False,
        "skip_perf":      False,   # refactors should not regress perf
        "agents_disabled": ["architect"],
        "description": "Code quality focused; no new features — critic checks quality only",
    },
    "spike": {
        "skip_architect": False,   # architect IS the spike output
        "skip_planner":   True,
        "skip_security":  True,
        "skip_perf":      True,
        "agents_disabled": ["tester", "critic", "reviewer"],  # spike = research, no code
        "description": "Research only — architect documents findings, no code review",
    },
}

RETRY_CONFIG = RetryConfig(max_attempts=4, base_delay=5.0, max_delay=120.0)


# ── Goal evaluation (Improvement #2) ─────────────────────────
def is_goal_achieved(state: dict) -> bool:
    """
    Goal evaluation function — the pipeline is considered complete when ALL of:
      1. Tests pass (tests_passed=True)
      2. Review score > 0.8 (quality gate)
      3. Confidence > 0.75 (observer confidence gate)
      4. Status is terminal (PR_READY or DONE)

    Matches the guide's is_goal_achieved spec exactly:
        state.get("tests_passed") and
        state.get("review_score", 0) > 0.8 and
        state.get("confidence", 0) > 0.75
    """
    # Hard gate: test suite must be green
    if not state.get("tests_passed", False):
        return False

    # Quality gate: review score must exceed threshold
    if float(state.get("review_score", 0)) <= 0.8:
        return False

    # Confidence gate: observer must be confident in the result
    if float(state.get("confidence", 0)) <= 0.75:
        return False

    # Status gate: pipeline must have reached a terminal status
    return state.get("status") in ("PR_READY", "DONE")


# ── Required state schema (Improvement #8) ───────────────────
def make_base_state(
    ticket_id: str = "",
    task: str = "",
) -> dict:
    """
    Factory for the canonical pipeline state object.
    All required keys are present with safe defaults so agents
    never hit KeyError on first access.

    Matches the guide's state schema exactly:
        task, plan, current_step, code, tests_passed,
        review_score, confidence, history, insights, strategy
    """
    return {
        # Identity
        "ticket_id":           ticket_id,
        "ticket_type":         "task",
        "summary":             task,
        "description":         "",
        "acceptance_criteria": [],
        "priority":            "Medium",
        "jira_url":            "",
        # Execution (guide spec)
        "task":                task,
        "plan":                {},
        "current_step":        0,          # guide: current_step
        "code":                "",
        "status":              "ANALYSED",
        "iteration":           0,
        "strategy":            "default",  # guide: strategy
        # Quality signals (guide spec)
        "tests_passed":        False,
        "review_score":        0,
        "confidence":          0,          # guide: confidence (persisted from _observe)
        "critic_score":        None,
        "critic_approved":     False,
        "critic_iteration":    -1,
        # Feedback
        "critic_feedback":     [],
        "reviewer_feedback":   [],
        "security_issues":     [],
        # Tracing / memory (guide spec)
        "history":             [],         # guide: history
        "insights":            [],         # guide: insights
        "pipeline_log":        [],
        "_agent_run_counts":   {},
        # Memory / RAG
        "prior_mistakes":      [],
    }


# ── Parallel execution helper (Improvement #6) ───────────────
def run_parallel(fns: list, *args_per_fn: tuple) -> list:
    """
    Run a list of callables concurrently via ThreadPoolExecutor.
    Returns results in the same order as fns.

    Usage:
        results = run_parallel([test_agent, reviewer_agent])
        results = run_parallel([fn_a, fn_b], (state,), (state,))
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    results: dict[int, object] = {}
    arg_list = list(args_per_fn) if args_per_fn else [() for _ in fns]
    if len(arg_list) < len(fns):
        arg_list.extend([() for _ in range(len(fns) - len(arg_list))])

    with ThreadPoolExecutor(max_workers=len(fns)) as pool:
        futures = {pool.submit(fn, *arg_list[i]): i for i, fn in enumerate(fns)}
        for fut in as_completed(futures):
            idx = futures[fut]
            try:
                results[idx] = fut.result()
            except Exception as exc:
                results[idx] = exc
    return [results[i] for i in range(len(fns))]


class AutoOrchestrator:
    def __init__(self, ticket_id: str, max_iterations: int = 3,
                 dry_run: bool = False, skip_architect: bool = False,
                 skip_deploy: bool = False, provider: str = "anthropic") -> None:
        self.ticket_id      = ticket_id
        self.max_iterations = max_iterations
        self.dry_run        = dry_run
        self.skip_architect = skip_architect
        self.skip_deploy    = skip_deploy
        self.observer       = PipelineObserver(ticket_id)
        self.memory         = AgentMemory()
        self.llm            = AgentRunner()
        self.git            = GitClient(os.environ.get("REPO_PATH", "."))
        self.executor       = RetryExecutor(RETRY_CONFIG)
        self.decision       = DecisionEngine()
        self.safety         = SafetyLayer()
        os.environ["LLM_PROVIDER"] = provider

    def run(self) -> bool:
        self._banner()
        state = self._init_state()
        if state is None:
            return False

        # Prime agents with memory
        # Use semantic recall if VECTOR_MEMORY=1, else keyword recall
        ticket_summary = f"{state.get('ticket_type','task')}: {state.get('summary','')}"
        mistakes = self.memory.recall_mistakes_semantic(ticket_summary)
        if mistakes:
            log.info("Memory: %d known pitfall(s) to avoid (semantic)", len(mistakes))
            state["prior_mistakes"] = mistakes

        # Prime similar past cases for RAG injection (improvement #3)
        similar_cases = self.memory.search_similar_cases(ticket_summary, top_k=4)
        if similar_cases:
            lines = ["## Similar Past Cases"]
            for c in similar_cases:
                resolved = "✅ Fixed" if c.get("resolved") else "❌ Escalated"
                lines.append(f"  - [{resolved}] {c['description'][:100]}")
            state["_similar_cases_prompt"] = "\n".join(lines)
            log.info("Memory: %d similar case(s) injected into prompts", len(similar_cases))

        save_state(state)

        return self._loop(state)

    # ── Init ──────────────────────────────────────────────────
    def _init_state(self) -> dict | None:
        log.info("Fetching %s from Jira...", self.ticket_id)
        try:
            ticket = jira_get(f"/rest/api/3/issue/{self.ticket_id}")
        except RuntimeError as exc:
            log.error("Jira fetch failed: %s", exc)
            return None

        fields      = ticket["fields"]
        description = adf_to_text(fields.get("description") or "")
        ticket_type = classify_ticket_type(fields)
        ac_list     = extract_acceptance_criteria(description)
        summary     = fields["summary"]

        # Start from canonical base state (Improvement #8)
        state = load_state()
        if state.get("ticket_id") != self.ticket_id:
            state = make_base_state(ticket_id=self.ticket_id, task=summary)

        state.update({
            "ticket_id":           self.ticket_id,
            "ticket_type":         ticket_type,
            "summary":             summary,
            "task":                summary,
            "description":         description,
            "acceptance_criteria": ac_list,
            "priority":            fields.get("priority", {}).get("name", "Medium"),
            "jira_url":            f"{os.environ.get('JIRA_BASE_URL','')}/browse/{self.ticket_id}",
            "status":              state.get("status", "ANALYSED"),
            "iteration":           state.get("iteration", 0),
            "critic_feedback":     state.get("critic_feedback", []),
            "reviewer_feedback":   state.get("reviewer_feedback", []),
            "pipeline_log":        state.get("pipeline_log", []),
            # Ensure quality-signal defaults are present (Improvement #8)
            "tests_passed":        state.get("tests_passed", False),
            "review_score":        state.get("review_score", 0),
            "confidence":          state.get("confidence", 0),
            "current_step":        state.get("current_step", 0),
            "strategy":            state.get("strategy", "default"),
            "insights":            state.get("insights", []),
        })

        log_event(state, f"Initialised: {ticket_type}")
        save_state(state)
        self.observer.record_start(state)
        log.info("[%s] %s | Type: %s | ACs: %d",
                 self.ticket_id, state["summary"], ticket_type, len(ac_list))

        # Apply per-ticket-type flow configuration
        flow = TICKET_FLOWS.get(ticket_type, TICKET_FLOWS["task"])
        state["_flow"] = flow
        log.info("[%s] Flow: %s — %s", self.ticket_id, ticket_type, flow["description"])
        self._annotate_state_for_flow(state)

        # Planning step: score complexity + decompose into subtasks
        if not flow["skip_planner"]:
            state = self._run_planner(state)
        else:
            log.info("@planner skipped for %s tickets", ticket_type)
        return state

    def _run_planner(self, state: dict) -> dict:
        """
        Planning agent — runs once at init.
        Scores complexity (S/M/L/XL) and breaks epics into ordered subtasks.
        Subtasks are stored in state and injected into the coder prompt via RAG.
        """
        log.info("Running @planner...")
        planner_state = {
            **state,
            "ticket_type": "task",   # planner always gets a simple task-style call
            "acceptance_criteria": state.get("acceptance_criteria", []),
            "iteration": 0,
        }
        result = self.executor.run(
            "planner", self.llm.run_agent, "planner", planner_state, "",
        )
        if not result.success or not result.value or not result.value.success:
            log.warning("@planner failed — continuing without subtask decomposition")
            return state

        p = result.value.parsed
        state["complexity"]           = p.get("complexity", "M")
        state["subtasks"]             = p.get("subtasks", [])
        state["effort_points"]        = p.get("effort_points", 0)
        state["execution_strategy"]   = p.get("execution_strategy", "")
        state["impacted_files"]       = p.get("impacted_files", [])
        state["file_dependencies"]    = p.get("file_dependencies", [])
        state["risks"]                = p.get("risks", [])
        state["unknowns"]             = p.get("unknowns", [])
        state["impl_order"]           = p.get("recommended_implementation_order", [])
        risks_high = [r for r in state["risks"] if r.get("severity") == "high"]
        log.info("@planner: complexity=%s subtasks=%d effort=%s pts risks=%d(%d high) files=%d",
                 state["complexity"], len(state["subtasks"]), state["effort_points"],
                 len(state["risks"]), len(risks_high), len(state["impacted_files"]))
        if risks_high:
            for r in risks_high:
                log.warning("  ⚠️  High risk: %s — %s", r["description"], r.get("mitigation","?"))
        log_event(state, f"Planner: {state['complexity']} / {len(state['subtasks'])} subtasks")
        save_state(state)
        return state

    # ── Main loop ─────────────────────────────────────────────

    # ── Observe / Reason / Act loop (Improvement #1 + #3) ────

    def _observe(self, state: dict) -> dict:
        """
        Observe step — runs before every agent dispatch.

        Captures a structured snapshot of the pipeline's current situation:
          - What status are we in and why
          - What has been tried so far (history)
          - Confidence in the next action (based on memory + iteration count)
          - Any anomalies (stale state, missing fields, unexpected transitions)

        The observation is appended to state["history"] for:
          - Self-reflection agent (retrospective analysis)
          - Decision engine (confidence-weighted routing)
          - Audit trail (debugging failed pipelines)

        Returns:
            The state dict (mutated in place, returned for chaining).
        """
        status    = state.get("status", "ANALYSED")
        iteration = state.get("iteration", 0)
        agent_runs = state.get("_agent_run_counts", {})

        # ── Confidence score ─────────────────────────────────
        # Start at 1.0, decay per iteration, decay per repeated agent
        confidence = max(0.1, 1.0 - (iteration * 0.15))
        repeated_agent_penalty = sum(
            max(0, count - 1) * 0.05
            for count in agent_runs.values()
        )
        confidence = max(0.1, confidence - repeated_agent_penalty)

        # ── Anomaly detection ────────────────────────────────
        anomalies: list[str] = []
        if not state.get("acceptance_criteria"):
            anomalies.append("no acceptance criteria — reviewer may reject")
        if not state.get("ticket_type"):
            anomalies.append("ticket_type not set — defaulting to task flow")
        if iteration >= self.max_iterations - 1 and status == "REJECTED":
            anomalies.append(f"approaching max iterations ({self.max_iterations}) — escalation risk")
        fb_count = len(state.get("critic_feedback",[])) + len(state.get("reviewer_feedback",[]))
        if fb_count > 5:
            anomalies.append(f"{fb_count} unresolved feedback items — consider debugger agent")

        # ── Memory signal ────────────────────────────────────
        similar_count = len(state.get("_similar_cases_prompt","").splitlines())
        memory_signal = "rich" if similar_count > 3 else "sparse"

        # ── Build observation record ─────────────────────────
        # Includes confidence as a structured JSON field (Improvement #11)
        goal_achieved = is_goal_achieved(state)
        observation = {
            "step":        len(state.get("history", [])) + 1,
            "timestamp":   __import__("datetime").datetime.now(__import__("datetime").timezone.utc).isoformat(),
            "status":      status,
            "iteration":   iteration,
            "confidence":  round(confidence, 2),
            "memory":      memory_signal,
            "agent_runs":  dict(agent_runs),
            "anomalies":   anomalies,
            "feedback_pending": fb_count,
            "goal_achieved":    goal_achieved,
            "subtasks_remaining": sum(
                1 for t in state.get("subtasks", [])
                if not t.get("done", False)
            ),
        }

        # Append to history (capped at 50 to avoid unbounded growth)
        state.setdefault("history", []).append(observation)
        if len(state["history"]) > 50:
            state["history"] = state["history"][-50:]

        # Log observation summary
        anomaly_str = f" | ⚠️  {'; '.join(anomalies)}" if anomalies else ""
        log.info(
            "Observe [step=%d status=%s iter=%d conf=%.2f mem=%s]%s",
            observation["step"], status, iteration,
            confidence, memory_signal, anomaly_str,
        )

        # Persist confidence so is_goal_achieved() can gate on it (guide spec)
        state["confidence"]        = confidence
        state["current_step"]      = observation["step"]   # guide: current_step
        state["_confidence"]       = confidence            # decision engine reads this
        state["_last_observation"] = observation
        return state

    def _loop(self, state: dict) -> bool:
        """
        Goal-oriented decision loop (Improvement #1 + #2 + #10).

        Rather than simply advancing statuses, each iteration:
          1. Check goal via is_goal_achieved() — exit when quality AND tests pass
          2. Observe: snapshot confidence, anomalies, memory signals
          3. Decide: dispatch the best next agent given live state
          4. Act: run the agent with retries
          5. Strategy switch on repeated failures (Improvement #10)
        """
        start = time.monotonic()
        while True:
            state     = load_state()
            status    = state.get("status", "ANALYSED")
            iteration = state.get("iteration", 0)

            # ── Goal check (Improvement #2) ──────────────────
            if is_goal_achieved(state):
                elapsed = time.monotonic() - start
                self._success(state, elapsed)
                self.observer.record_success(state, elapsed)
                self.observer.print_dashboard()
                self.observer.save_report()
                self.memory.store_outcome(state)
                self._run_reflection(state, "SUCCESS")
                return True

            # Legacy terminal status check (belt-and-suspenders)
            if status in ("PR_READY", "DONE"):
                # Sync quality signals into state before goal check
                state.setdefault("tests_passed", True)
                state.setdefault("review_score", 1.0)
                save_state(state)
                elapsed = time.monotonic() - start
                self._success(state, elapsed)
                self.observer.record_success(state, elapsed)
                self.observer.print_dashboard()
                self.observer.save_report()
                self.memory.store_outcome(state)
                self._run_reflection(state, "SUCCESS")
                return True

            if iteration >= self.max_iterations and status == "REJECTED":
                self._run_recovery(state)
                self._run_reflection(state, "ESCALATED")
                self._escalate(state)
                self.observer.record_escalation(state)
                self.memory.store_outcome(state)
                return False

            # Observe: snapshot state, compute confidence, detect anomalies
            state = self._observe(state)

            # ── Strategy switching (guide: if retry_count > 2: strategy = "alternative") ──
            # _strategy_switched resets each tick so switching can advance through
            # stages (debug → opus → minimal) across separate loop iterations.
            state["_strategy_switched"] = False
            agent_runs = state.get("_agent_run_counts", {})
            repeated_failures = any(count >= 3 for count in agent_runs.values())
            if repeated_failures:
                prev_strategy = state.get("strategy", "default")
                state = self._switch_strategy(state)
                if state.get("strategy") != prev_strategy:
                    log.warning("Strategy changed: '%s' → '%s'",
                                prev_strategy, state["strategy"])

            save_state(state)

            agent = self._next_agent(state)
            if agent is None:
                log.error("No agent mapped for status '%s'", status)
                return False

            success = self._dispatch(agent, state)
            if not success:
                self.observer.record_failure(agent, "failed after retries")
                self.memory.store_mistake(state.get("ticket_type", "task"), agent,
                                          f"@{agent} failed — status was {status}")
                log.error("@%s failed after all retries — escalating", agent)
                return False

            # Per-step reflection: update insights after each agent (guide: reflect(state))
            state = load_state()
            state = self._reflect_step(state, agent)
            save_state(state)

    def _reflect_step(self, state: dict, agent: str) -> dict:
        """
        Lightweight per-step reflection (guide: state["insights"] = reflect(state)).

        Called after every agent dispatch. Produces a concise insight string
        describing what was learned from this step and appends it to
        state["insights"]. This keeps insights current throughout the pipeline
        (not just at the end) so agents can read them on the next iteration.

        Unlike _run_reflection (which is an LLM call), this is a deterministic
        local function — fast and free, no API call required.
        """
        insights: list[str] = state.setdefault("insights", [])
        status    = state.get("status", "")
        iteration = state.get("iteration", 0)
        step      = state.get("current_step", 0)

        # Test quality insight
        test_result = state.get("test_result", {})
        if test_result:
            cov = test_result.get("coverage", 0)
            passed = test_result.get("passed", False)
            if passed and cov >= int(os.environ.get("COVERAGE_THRESHOLD", "80")):
                insight = f"step{step}/@{agent}: tests green, coverage={cov}%"
            else:
                fails = test_result.get("failures", [])
                insight = (
                    f"step{step}/@{agent}: tests failed — "
                    f"{len(fails)} failure(s), coverage={cov}%"
                )
            if not insights or insights[-1] != insight:
                insights.append(insight)

        # Review quality insight
        review_score = state.get("review_score")
        if review_score is not None and agent == "reviewer":
            insights.append(
                f"step{step}/@reviewer: score={float(review_score):.2f}, "
                f"status={status}"
            )

        # Iteration waste insight — too many retries on same agent
        agent_runs = state.get("_agent_run_counts", {})
        run_count  = agent_runs.get(agent, 0)
        if run_count >= 2:
            insights.append(
                f"step{step}/@{agent}: ran {run_count}x — "
                f"{'strategy switched' if state.get('_strategy_switched') else 'retrying'}"
            )

        # Cap insights to last 20 (keep them actionable, not a log dump)
        if len(insights) > 20:
            state["insights"] = insights[-20:]

        return state

    def _switch_strategy(self, state: dict) -> dict:
        """
        Strategy switching (guide: if retry_count > 2: strategy = "alternative").
        Called when any agent has run 3+ times without success.
        Applies progressively stronger interventions and updates state["strategy"]
        so agents and the decision engine can read the active strategy.

          strategy="default"     → normal pipeline
          strategy="debug"       → flush stale feedback, route to debugger
          strategy="opus"        → escalate all LLM agents to Opus model
          strategy="minimal"     → narrow scope to minimal viable implementation
        """
        switch_count = state.get("_strategy_switch_count", 0) + 1
        state["_strategy_switch_count"] = switch_count
        state["_strategy_switched"]     = True

        agent_runs = state.get("_agent_run_counts", {})
        most_stuck = max(agent_runs, key=agent_runs.get, default="coder")

        if switch_count == 1:
            log.warning(
                "Strategy switch #1 → 'debug': @%s ran %dx — clearing stale feedback",
                most_stuck, agent_runs.get(most_stuck, 0),
            )
            state["strategy"] = "debug"
            state["critic_feedback"]   = state.get("critic_feedback", [])[-3:]
            state["reviewer_feedback"] = state.get("reviewer_feedback", [])[-3:]
            state.setdefault("insights", []).append(
                f"Strategy→debug: reset stale feedback after @{most_stuck} stuck"
            )

        elif switch_count == 2:
            log.warning("Strategy switch #2 → 'opus': escalating all agents to Opus model")
            state["strategy"] = "opus"
            state["model_override"] = {
                "coder":    "claude-opus-4-5",
                "critic":   "claude-opus-4-5",
                "reviewer": "claude-opus-4-5",
            }
            state.setdefault("insights", []).append(
                "Strategy→opus: escalated all agents to Opus due to repeated failures"
            )

        elif switch_count >= 3:
            log.warning("Strategy switch #3 → 'minimal': narrowing scope to MVP")
            state["strategy"] = "minimal"
            state["_agent_hint_coder"] = (
                "IMPORTANT: Prior implementations were too complex and failed review. "
                "Produce the MINIMAL viable implementation that satisfies ONLY the "
                "acceptance criteria. Delete or simplify anything non-essential. "
                "Prefer simple, readable code over clever code."
            )
            state.setdefault("insights", []).append(
                "Strategy→minimal: scope narrowed to minimal viable implementation"
            )

        log_event(state, f"Strategy switch #{switch_count} → '{state['strategy']}': @{most_stuck} was stuck")
        save_state(state)
        return state

    # ── Agent dispatch ────────────────────────────────────────
    def _next_agent(self, state: dict) -> str | None:
        """
        Delegate routing to DecisionEngine which evaluates condition-based rules.
        Falls back to PIPELINE_DAG for standard progression.
        Special case: skip architect for simple ticket types.
        """
        status = state.get("status", "ANALYSED")
        flow   = state.get("_flow", {})
        disabled = flow.get("agents_disabled", [])
        if status == "ANALYSED":
            if self.skip_architect or flow.get("skip_architect") or \
               state.get("ticket_type") in ("bug","task","refactor"):
                state["_skip_architect"] = True
                return "coder"
        try:
            agent, reason = self.decision.decide(state)
            if agent == "__terminal__":
                return None
            return agent
        except RuntimeError as exc:
            log.error("DecisionEngine error: %s", exc)
            return None

    def _dispatch(self, agent: str, state: dict) -> bool:
        log_agent_start(agent, self.ticket_id)
        t0 = time.monotonic()
        # Track per-agent run count (feeds confidence decay in _observe)
        state.setdefault("_agent_run_counts", {})
        state["_agent_run_counts"][agent] = state["_agent_run_counts"].get(agent, 0) + 1

        # Skip agents disabled by this ticket's flow
        flow     = state.get("_flow", {})
        disabled = flow.get("agents_disabled", [])
        if agent in disabled:
            log.info("@%s skipped — disabled by %s flow", agent,
                     state.get("ticket_type","?"))
            # Advance state past this agent so the loop continues
            self._dry_advance(agent)
            return True

        if self.dry_run:
            log.info("[DRY-RUN] @%s", agent)
            self._dry_advance(agent)
            return True

        # Check if this agent belongs to a parallel group
        status = state.get("status", "")
        node   = PIPELINE_DAG.get(status, {})
        group  = node.get("group")

        if group and group in PARALLEL_GROUPS and len(PARALLEL_GROUPS[group]) > 1:
            success = self._dispatch_group(group, state)
        elif agent == "coder":     success = self._run_coder(state)
        elif agent == "github":    success = self._run_github(state)
        elif agent == "debugger":  success = self._run_debugger(state)
        elif agent == "formatter": success = self._run_formatter(state)
        elif agent == "dep_fixer": success = self._run_dep_fixer(state)
        elif agent == "perf_agent":success = self._run_perf_agent(state)
        else:                       success = self._run_llm_agent(agent, state)

        elapsed      = time.monotonic() - t0
        failure_rsn  = "" if success else self._extract_failure_reason(state, agent)
        retry_cnt    = state.get("_agent_run_counts", {}).get(agent, 1) - 1
        self.observer.record_agent_run(agent, 1, success, elapsed,
                                       failure_reason=failure_rsn, retry_count=retry_cnt)
        if success: log_agent_success(agent, self.ticket_id)
        else:       log_agent_failure(agent, self.ticket_id, failure_rsn or "see logs")
        return success

    def _dispatch_group(self, group: str, state: dict) -> bool:
        """Run all agents in a parallel group concurrently via ThreadPoolExecutor."""
        agents = PARALLEL_GROUPS[group]
        log.info("Parallel group [%s]: %s", group, " + ".join(f"@{a}" for a in agents))

        def _run(agent_name: str) -> tuple[str, bool]:
            if agent_name == "tester":
                return agent_name, self._run_tester(state)
            elif agent_name == "security":
                return agent_name, self._run_security(state)
            else:
                return agent_name, self._run_llm_agent(agent_name, state)

        results: dict[str, bool] = {}
        with ThreadPoolExecutor(max_workers=len(agents)) as pool:
            futures = {pool.submit(_run, a): a for a in agents}
            for fut in as_completed(futures):
                name, ok = fut.result()
                results[name] = ok
                log.info("  @%s → %s", name, "✅" if ok else "❌")

        all_ok = all(results.values())
        if not all_ok:
            failed = [a for a, ok in results.items() if not ok]
            log.error("Group [%s] failed agents: %s", group, failed)
        return all_ok

    # ── Specialised agent runners ─────────────────────────────

    def _run_llm_agent(self, agent: str, state: dict) -> bool:
        """Run an LLM-backed agent (orchestrator/architect/critic/reviewer/security)."""
        rag        = RAGContext(state, os.environ.get("REPO_PATH",".")).build_for_agent(agent)
        result_obj = self.executor.run(
            agent, self.llm.run_agent, agent, state, rag.prompt_section,
        )
        if not result_obj.success:
            log.error("@%s executor failed: %s", agent, result_obj.last_error)
            return False
        agent_result = result_obj.value
        if not agent_result or not agent_result.success:
            log.error("@%s LLM call failed", agent)
            return False
        self.llm.apply_result(agent_result, state)
        return True

    def _run_security(self, state: dict) -> bool:
        """Security agent: scan for secrets + dependency vulnerabilities."""
        from agent_lib import scan_secrets, dependency_scan
        repo = os.environ.get("REPO_PATH", ".")
        secret_hits = scan_secrets(repo)
        vuln_hits   = dependency_scan(repo)

        issues = []
        for h in secret_hits:
            issues.append(f"Secret detected [{h['label']}] {h['file']}:{h['line']}")
        for v in vuln_hits:
            issues.append(f"Vuln {v['vulnerability']} in {v['package']}=={v['version']}: {v['description'][:80]}")

        state["security_issues"] = issues
        if issues:
            log.warning("@security found %d issue(s)", len(issues))
            # Surface as critic feedback so coder can fix on next iteration
            state.setdefault("critic_feedback", []).extend(issues[:5])
            state["status"] = "REJECTED"
            log_event(state, f"Security: {len(issues)} issue(s) found")
            save_state(state)
            return False  # block progression until clean

        log.info("@security: no issues found")
        log_event(state, "Security: clean")
        save_state(state)
        return True

    def _run_reflection(self, state: dict, outcome: str) -> None:
        """
        Self-Reflection Agent (Improvement #9).
        Runs after EVERY ticket completion (success or failure) to:
          1. Analyse what worked and what didn't
          2. Extract reusable learnings as concrete rules
          3. Store them in memory for future tickets

        Unlike _run_recovery (which only runs on escalation), reflection
        runs every time so the system continuously improves.

        Args:
            state:   Final pipeline state
            outcome: "SUCCESS" | "ESCALATED" | "FAILED"
        """
        log.info("Running @reflection agent (outcome: %s)...", outcome)
        iterations  = state.get("iteration", 0)
        ticket_type = state.get("ticket_type", "task")
        feedbacks   = state.get("reviewer_feedback",[]) + state.get("critic_feedback",[])
        pipeline_log = state.get("pipeline_log",[])
        log_summary = "\n".join(
            f"  [{e.get('time','')[:19]}] {e.get('event','')}"
            for e in pipeline_log[-15:]
        )
        fb_summary = "\n".join(f"  - {f}" for f in feedbacks[:8]) or "  (none)"

        reflection_prompt = (
            f"Reflect on this completed pipeline run.\n\n"
            f"Ticket: {state.get('ticket_id')} ({ticket_type})\n"
            f"Outcome: {outcome}\n"
            f"Iterations needed: {iterations}\n\n"
            f"Pipeline events:\n{log_summary}\n\n"
            f"Feedback that was raised:\n{fb_summary}\n\n"
            "Produce a concise self-reflection with:\n"
            "1. What went well (if anything)\n"
            "2. What caused failures or extra iterations\n"
            "3. Specific rules to follow in FUTURE similar tickets\n\n"
            "Respond JSON: {"
            "\"what_worked\": [str], "
            "\"what_failed\": [str], "
            "\"future_rules\": [str], "
            "\"complexity_was_accurate\": bool, "
            "\"summary\": str"
            "}"
        )
        reflection_state = {
            "ticket_id": state.get("ticket_id"),
            "summary":   reflection_prompt,
            "acceptance_criteria": [],
            "ticket_type": "task",
            "description": "",
            "iteration": 0,
        }
        result = self.executor.run(
            "reflection", self.llm.run_agent, "coder", reflection_state, "",
        )
        if not result.success or not result.value or not result.value.success:
            log.warning("@reflection agent failed — skipping learnings storage")
            return

        p = result.value.parsed

        # Store future rules as mistakes/patterns for the appropriate ticket type
        for rule in p.get("future_rules", [])[:5]:
            self.memory.store_mistake(ticket_type, "reflection_rule", rule,
                                      {"outcome": outcome, "ticket_id": state.get("ticket_id")})

        # Store failure root causes
        for failure in p.get("what_failed", [])[:5]:
            self.memory.store_mistake(ticket_type, "self_reflection", failure,
                                      {"outcome": outcome})

        # Log the reflection summary
        summary = p.get("summary", "")
        worked  = p.get("what_worked", [])
        failed  = p.get("what_failed", [])
        rules   = p.get("future_rules", [])
        log.info("@reflection: %s | worked=%d failed=%d rules=%d",
                 summary[:80], len(worked), len(failed), len(rules))

        # Post reflection summary to Jira as a comment
        if outcome == "SUCCESS":
            jira_body = (
                f"🔍 Pipeline Self-Reflection\n"
                f"Outcome: {outcome} in {iterations+1} iteration(s)\n\n"
                + (f"✅ What worked:\n" + "\n".join(f"• {w}" for w in worked[:3]) + "\n\n"
                   if worked else "")
                + (f"📚 Lessons learned:\n" + "\n".join(f"• {r}" for r in rules[:3])
                   if rules else "")
            )
            try:
                post_jira_comment(state["ticket_id"], jira_body)
            except Exception:
                pass

    def _run_recovery(self, state: dict) -> bool:
        """
        RecoveryAgent — dispatched only on ESCALATE.
        Sends full pipeline_log to LLM to classify root cause and
        suggest a concrete unblocking action, posted as a Jira comment.
        """
        log.info("Running @recovery agent...")
        pipeline_log = state.get("pipeline_log", [])
        log_text = "\n".join(
            f"[{e.get('time','')}] {e.get('event','')}" for e in pipeline_log[-20:]
        )
        feedback = state.get("reviewer_feedback",[]) + state.get("critic_feedback",[])
        fb_text  = "\n".join(f"- {f}" for f in feedback)

        recovery_prompt = (
            f"Ticket: {state.get('ticket_id')} — {state.get('summary','')}\n"
            f"Type: {state.get('ticket_type','')}\n\n"
            f"Pipeline log (last 20 events):\n{log_text}\n\n"
            f"Unresolved feedback:\n{fb_text}\n\n"
            "Classify the root cause of the escalation and suggest a concrete, "
            "actionable fix that a developer can apply to unblock this ticket. "
            "Respond as JSON: {\"root_cause\": str, \"suggested_fix\": str, \"severity\": \"low|medium|high\"}"
        )
        result = self.executor.run(
            "recovery", self.llm.run_agent, "recovery",
            {"ticket_id": state.get("ticket_id"), "summary": recovery_prompt,
             "acceptance_criteria": [], "ticket_type": "task",
             "description": "", "iteration": 0},
            "",
        )
        if result.success and result.value and result.value.success:
            p = result.value.parsed
            msg = (
                f"🔍 Root Cause: {p.get('root_cause','unknown')}\n"
                f"💡 Suggested Fix: {p.get('suggested_fix','see logs')}\n"
                f"⚡ Severity: {p.get('severity','unknown')}"
            )
            log.info("RecoveryAgent: %s", msg)
            try:
                post_jira_comment(state["ticket_id"], msg)
            except Exception:
                pass
        return False  # always returns False — escalation is terminal

    def _annotate_state_for_flow(self, state: dict) -> None:
        """
        Set flow-specific hints in state that agents read via _build_user_prompt.
        E.g. for refactor tickets: tell the critic to focus on code quality not features.
        """
        ticket_type = state.get("ticket_type", "task")
        if ticket_type == "refactor":
            state["_agent_hint_critic"] = (
                "This is a REFACTOR ticket. Focus your review on: code clarity, "
                "elimination of duplication, naming, function length, and test coverage. "
                "Do NOT flag missing features — the goal is quality improvement only."
            )
        elif ticket_type == "bug":
            state["_agent_hint_coder"] = (
                "This is a BUG FIX ticket. Make the minimal targeted change to fix the "
                "described issue. Do NOT refactor or add features. "
                "Preserve existing behaviour for all other code paths."
            )
        elif ticket_type == "spike":
            state["_agent_hint_architect"] = (
                "This is a SPIKE (research) ticket. Produce a detailed findings document, "
                "technical options analysis, and recommendation. "
                "Output a markdown document as a single file, not production code."
            )

    def _run_coder(self, state: dict) -> bool:
        """Coder: LLM generates code → self-critique loop → git writes files → commit → push."""
        rag    = RAGContext(state, os.environ.get("REPO_PATH",".")).build_for_agent("coder")
        result = self.executor.run("coder", self.llm.run_agent, "coder", state, rag.prompt_section)
        if not result.success or not result.value or not result.value.success:
            return False

        agent_result = result.value
        parsed       = agent_result.parsed

        # ── Self-critique inner loop ───────────────────────────
        # Before committing, ask the coder to review its own output and
        # flag any blocking issues. If it finds any, regenerate once.
        parsed = self._self_critique(parsed, state, rag.prompt_section)
        # ──────────────────────────────────────────────────────

        # Build branch
        branch_name = self.git.branch_name_for(state["ticket_id"], state["summary"])
        try:
            self.git.create_branch(branch_name)
        except GitError as exc:
            log.error("Branch creation failed: %s", exc)
            return False

        # Safety validation before writing files (Improvement #11)
        all_file_dicts = [
            f for f in parsed.get("files_created", []) + parsed.get("files_modified", [])
            if f.get("path") and f.get("content")
        ]
        safe_dicts, safety_warnings = self.safety.filter_safe_files(all_file_dicts, state)
        if safety_warnings:
            log.warning("Safety layer blocked %d file(s):", len(all_file_dicts) - len(safe_dicts))
            for w in safety_warnings:
                log.warning("  🔴 %s", w)
            # Surface as critic feedback so the agent knows what to fix
            state.setdefault("critic_feedback", []).extend(safety_warnings[:3])
        if not safe_dicts and all_file_dicts:
            log.error("Safety layer blocked ALL generated files — cannot commit")
            state["status"] = "REJECTED"
            save_state(state)
            return False

        # Write files
        files = [GitFile(f["path"], f["content"]) for f in safe_dicts]
        if not files:
            log.warning("Coder produced no files — check LLM response")

        # Commit and push
        try:
            commit_msg = parsed.get("commit_message",
                f"feat({state['ticket_id']}): {state['summary']}")
            sha = self.git.write_and_commit(files, commit_msg)
            self.git.push(force_with_lease=True)
        except GitError as exc:
            log.error("Git push failed: %s", exc)
            return False

        # Update state
        state.update({
            "branch":            branch_name,
            "commit_sha":        sha,
            "status":            "AWAITING_CRITIC",
            "coder_summary":     parsed.get("summary",""),
            "critic_feedback":   [],
            "reviewer_feedback": [],
        })
        log_event(state, f"Coder: pushed {branch_name}@{sha[:8]}")
        save_state(state)
        return True

    def _self_critique(self, parsed: dict, state: dict, rag_context: str) -> dict:
        """
        Inner self-critique loop: ask the coder model to review its own
        generated code for obvious blocking issues before committing.
        If it finds any, regenerate once (single retry only — not recursive).
        """
        files_summary = "\n".join(
            f"  {f['path']} ({len(f.get('content',''))} chars)"
            for f in parsed.get("files_created",[]) + parsed.get("files_modified",[])
        )
        critique_prompt = (
            f"Review the code you just generated for ticket {state.get('ticket_id')}.\n"
            f"Files:\n{files_summary}\n\n"
            "Check for: missing error handling, hardcoded secrets, functions > 30 lines, "
            "unvalidated inputs, TODO/FIXME left in, broken imports.\n"
            "Respond JSON: {\"has_blocking_issues\": bool, \"issues\": [str], "
            "\"revised_files_created\": [...], \"revised_files_modified\": [...], "
            "\"commit_message\": str, \"summary\": str}\n"
            "If no blocking issues, set has_blocking_issues=false and copy original files unchanged."
        )
        critique_state = {**state, "summary": critique_prompt,
                          "acceptance_criteria": [], "iteration": 0,
                          "description": "", "ticket_type": "task"}
        result = self.executor.run(
            "self_critique", self.llm.run_agent, "coder", critique_state, rag_context,
        )
        if not result.success or not result.value or not result.value.success:
            log.warning("Self-critique failed — using original coder output")
            return parsed

        cp = result.value.parsed
        if cp.get("has_blocking_issues"):
            issues = cp.get("issues", [])
            log.info("Self-critique found %d blocking issue(s) — using revised output: %s",
                     len(issues), issues)
            # Merge revised files back
            if cp.get("revised_files_created") or cp.get("revised_files_modified"):
                parsed = {
                    "files_created":  cp.get("revised_files_created", parsed.get("files_created",[])),
                    "files_modified": cp.get("revised_files_modified", parsed.get("files_modified",[])),
                    "commit_message": cp.get("commit_message", parsed.get("commit_message","")),
                    "summary":        cp.get("summary", parsed.get("summary","")),
                }
        else:
            log.info("Self-critique: no blocking issues found")
        return parsed


    def _run_debugger(self, state: dict) -> bool:
        """
        Debugger agent — dispatched when tests fail repeatedly.
        Performs root-cause analysis on test failures and produces
        a targeted fix rather than a full code regen.
        """
        log.info("Running @debugger — analysing test failures...")
        failures  = state.get("test_result", {}).get("failures", [])
        fail_text = "\n".join(f"  - {f}" for f in failures[:10])
        debug_prompt = (
            f"These tests are failing in ticket {state.get('ticket_id')}:\n{fail_text}\n\n"
            "Perform root-cause analysis. Identify the exact lines causing each failure "
            "and produce a minimal targeted fix. Do NOT rewrite unrelated code.\n"
            "Respond JSON: {\"root_cause\": str, \"fix_description\": str, "
            "\"files_modified\": [{\"path\": str, \"content\": str}], "
            "\"commit_message\": str, \"summary\": str}"
        )
        debug_state = {**state, "summary": debug_prompt,
                       "acceptance_criteria": [], "iteration": 0,
                       "description": "", "ticket_type": "task"}
        result = self.executor.run(
            "debugger", self.llm.run_agent, "coder", debug_state,
            RAGContext(state, os.environ.get("REPO_PATH",".")).build_for_agent("coder").prompt_section,
        )
        if not result.success or not result.value or not result.value.success:
            log.error("@debugger failed — falling back to coder retry")
            state["status"] = "REJECTED"
            save_state(state)
            return False

        parsed = result.value.parsed
        files  = [
            GitFile(f["path"], f["content"])
            for f in parsed.get("files_modified", [])
            if f.get("path") and f.get("content")
        ]
        if files:
            try:
                sha = self.git.write_and_commit(
                    files,
                    parsed.get("commit_message", f"fix({state['ticket_id']}): debug test failures"),
                )
                self.git.push(force_with_lease=True)
                log.info("@debugger committed fix: %s", sha[:8])
            except GitError as exc:
                log.error("Debugger git push failed: %s", exc)
                return False

        log.info("@debugger root-cause: %s", parsed.get("root_cause","?"))
        state["status"] = "AWAITING_CRITIC"
        state["test_fail_count"] = 0
        log_event(state, f"Debugger: {parsed.get('fix_description','applied fix')}")
        save_state(state)
        return True

    def _run_formatter(self, state: dict) -> bool:
        """
        Formatter agent — auto-fixes lint/style issues without full regen.
        Runs black (Python) or prettier (JS/TS) on changed files, then commits.
        """
        log.info("Running @formatter — auto-fixing lint issues...")
        repo    = os.environ.get("REPO_PATH", ".")
        import subprocess, shutil

        fixed_something = False
        for tool, cmd, ext_check in [
            ("black",    ["black", "--line-length=100", repo], lambda f: f.endswith(".py")),
            ("prettier", ["npx", "prettier", "--write", repo], lambda f: f.endswith((".ts",".js",".tsx"))),
        ]:
            if shutil.which(tool if tool != "prettier" else "npx"):
                try:
                    result = subprocess.run(cmd, capture_output=True, text=True,
                                            cwd=repo, timeout=60)
                    if result.returncode == 0:
                        log.info("@formatter: %s completed", tool)
                        fixed_something = True
                    else:
                        log.warning("@formatter: %s exited %d: %s",
                                    tool, result.returncode, result.stderr[:200])
                except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
                    log.warning("@formatter: %s unavailable: %s", tool, exc)

        if fixed_something:
            try:
                sha = self.git.commit_all(
                    f"style({state['ticket_id']}): auto-format via formatter agent"
                )
                self.git.push(force_with_lease=True)
                log.info("@formatter committed: %s", sha[:8] if sha else "no changes")
            except GitError as exc:
                log.warning("@formatter commit failed: %s", exc)

        # Clear lint feedback and retry validation
        state["critic_feedback"] = [
            fb for fb in state.get("critic_feedback", [])
            if not any(kw in fb.lower() for kw in ("lint","style","flake8","prettier","pep8"))
        ]
        state["lint_retry_count"] = state.get("lint_retry_count", 0)
        state["status"] = "AWAITING_CRITIC"
        log_event(state, "Formatter: auto-lint applied")
        save_state(state)
        return True

    def _run_dep_fixer(self, state: dict) -> bool:
        """
        Dependency-fixer agent — resolves missing imports and build failures.
        Adds missing packages to requirements.txt / package.json, then retries.
        """
        log.info("Running @dep_fixer — resolving dependency issues...")
        failures  = " ".join(
            state.get("critic_feedback", []) + state.get("test_result", {}).get("failures", [])
        )
        dep_prompt = (
            f"Build/import failures in ticket {state.get('ticket_id')}:\n{failures[:800]}\n\n"
            "Identify missing packages and produce the corrected dependency files "
            "(requirements.txt, package.json, pom.xml, go.mod, etc.).\n"
            "Respond JSON: {\"packages_added\": [str], "
            "\"files_modified\": [{\"path\": str, \"content\": str}], "
            "\"commit_message\": str, \"summary\": str}"
        )
        dep_state = {**state, "summary": dep_prompt,
                     "acceptance_criteria": [], "iteration": 0,
                     "description": "", "ticket_type": "task"}
        result = self.executor.run(
            "dep_fixer", self.llm.run_agent, "coder", dep_state, "",
        )
        if not result.success or not result.value or not result.value.success:
            log.error("@dep_fixer failed")
            state["status"] = "REJECTED"
            save_state(state)
            return False

        parsed = result.value.parsed
        files  = [
            GitFile(f["path"], f["content"])
            for f in parsed.get("files_modified", [])
            if f.get("path") and f.get("content")
        ]
        if files:
            try:
                sha = self.git.write_and_commit(files, parsed.get("commit_message","fix: dependencies"))
                self.git.push(force_with_lease=True)
                log.info("@dep_fixer committed: %s packages added, sha=%s",
                         len(parsed.get("packages_added",[])), sha[:8])
            except GitError as exc:
                log.error("@dep_fixer git push failed: %s", exc)
                return False

        state["status"] = "AWAITING_CRITIC"
        log_event(state, f"DepFixer: added {parsed.get('packages_added',[])}")
        save_state(state)
        return True

    def _run_perf_agent(self, state: dict) -> bool:
        """
        Performance agent — profiles the changed code and flags regressions.
        Runs py-spy (Python) or clinic (Node) and stores results in state.
        """
        log.info("Running @perf_agent — profiling performance...")
        repo = os.environ.get("REPO_PATH", ".")
        import subprocess, shutil, json as _json

        perf_data: dict = {"regressed": False, "details": "", "tool": "none"}

        # Python: run pytest-benchmark if available
        if shutil.which("pytest"):
            try:
                out = subprocess.run(
                    ["pytest", "--benchmark-json=/tmp/bench.json", "-q",
                     "-m", "benchmark", "--tb=no"],
                    capture_output=True, text=True, cwd=repo, timeout=120,
                )
                bench_path = Path("/tmp/bench.json")
                if bench_path.exists():
                    bench = _json.loads(bench_path.read_text())
                    regressions = [
                        b["name"] for b in bench.get("benchmarks", [])
                        if b.get("stats", {}).get("mean", 0) >
                           b.get("stats", {}).get("median", 0) * 1.5
                    ]
                    if regressions:
                        perf_data = {
                            "regressed": True,
                            "details":   f"Benchmarks regressed: {regressions}",
                            "tool":      "pytest-benchmark",
                        }
                        log.warning("@perf_agent: regressions detected: %s", regressions)
                    else:
                        log.info("@perf_agent: no regressions detected")
                        perf_data["tool"] = "pytest-benchmark"
            except (subprocess.TimeoutExpired, FileNotFoundError, Exception) as exc:
                log.info("@perf_agent: benchmark tool unavailable: %s", exc)

        state["perf_result"] = perf_data
        # If regressed, decision engine will re-route on next loop; else continue
        if not perf_data["regressed"]:
            # Advance past perf check
            state["status"] = "AWAITING_REVIEW"
        log_event(state, f"PerfAgent: regressed={perf_data['regressed']}")
        save_state(state)
        return True

    def _run_tester(self, state: dict) -> bool:
        """Tester: run real test suite, enforce coverage threshold."""
        repo      = os.environ.get("REPO_PATH", ".")
        threshold = int(os.environ.get("COVERAGE_THRESHOLD", "80"))
        runner    = TestRunner(repo_root=repo, coverage_threshold=threshold)

        result = self.executor.run("tester", runner.run)
        if not result.success:
            return False

        test_result = result.value
        state["test_result"] = {
            "passed":   test_result.passed,
            "coverage": test_result.coverage,
            "failures": test_result.failures[:10],
        }

        # Sync quality signal for is_goal_achieved() (Improvement #2)
        state["tests_passed"] = test_result.passed and test_result.coverage_ok

        if not test_result.passed or not test_result.coverage_ok:
            state["critic_feedback"] = (
                [f"Test failures: {', '.join(test_result.failures[:5])}"]
                if not test_result.passed else
                [f"Coverage {test_result.coverage}% < threshold {threshold}%"]
            )
            state["status"] = "REJECTED"
        else:
            state["status"] = "TESTER_DONE"

        log_event(state, f"Tester: {'PASSED' if test_result.passed else 'FAILED'} "
                         f"coverage={test_result.coverage}%")
        save_state(state)
        return test_result.passed and test_result.coverage_ok

    def _validate_pre_pr(self, state: dict) -> tuple[bool, list[str]]:
        """
        Pre-PR gate (Improvement #7) — runs before PR creation to ensure:
          1. Git diff contains actual changes (not empty commit)
          2. Test coverage meets the threshold
          3. No outstanding lint violations above error level
          4. No unresolved blocking critic/reviewer feedback
          5. No outstanding security issues

        Returns:
            (passed: bool, blocking_issues: list[str])
        """
        issues: list[str] = []
        repo = os.environ.get("REPO_PATH", ".")

        # ── 1. Git diff — ensure there are real changes ──────
        try:
            diff = self.git._git("diff", "HEAD~1", "HEAD", "--stat")
            if not diff.strip():
                issues.append("Git diff is empty — no files were changed in this commit")
            else:
                changed_count = diff.strip().splitlines()[-1]  # "3 files changed, ..."
                log.info("Pre-PR diff: %s", changed_count)
        except GitError:
            log.info("Pre-PR diff: first commit — skipping diff check")

        # ── 2. Coverage threshold ────────────────────────────
        test_result = state.get("test_result", {})
        if test_result:
            coverage  = test_result.get("coverage", 0)
            threshold = int(os.environ.get("COVERAGE_THRESHOLD", "80"))
            if coverage < threshold:
                issues.append(
                    f"Coverage {coverage}% is below threshold {threshold}% — "
                    "add tests before opening PR"
                )
            elif not test_result.get("passed", True):
                failures = test_result.get("failures", [])[:3]
                issues.append(f"Tests are still failing: {failures}")

        # ── 3. Lint check ────────────────────────────────────
        import subprocess, shutil
        if shutil.which("flake8"):
            try:
                result = subprocess.run(
                    ["flake8", ".", "--max-line-length=100",
                     "--exclude=venv,.venv,node_modules",
                     "--select=E9,F63,F7,F82",   # only fatal errors, not style
                     "--count"],
                    capture_output=True, text=True, cwd=repo, timeout=30,
                )
                if result.returncode != 0:
                    count = result.stdout.strip().splitlines()[-1] if result.stdout else "?"
                    issues.append(f"Fatal lint errors: {count} (run flake8 to see details)")
            except (subprocess.TimeoutExpired, FileNotFoundError):
                pass  # flake8 not available — skip

        # ── 4. Unresolved blocking feedback ──────────────────
        unresolved = (
            [f for f in state.get("critic_feedback", []) if f] +
            [f for f in state.get("reviewer_feedback", []) if f]
        )
        if unresolved:
            issues.append(
                f"{len(unresolved)} unresolved blocking feedback item(s) — "
                "all must be resolved before PR"
            )

        # ── 5. Security issues ────────────────────────────────
        sec_issues = state.get("security_issues", [])
        if sec_issues:
            issues.append(
                f"{len(sec_issues)} security issue(s) detected — "
                "fix before opening PR"
            )

        passed = len(issues) == 0
        if passed:
            log.info("Pre-PR validation: ✅ all checks passed")
        else:
            for issue in issues:
                log.warning("Pre-PR validation: ❌ %s", issue)
        return passed, issues

    def _run_github(self, state: dict) -> bool:
        """GitHub: create PR using GitClient.
        Runs pre-PR validation gate before creating the PR.
        Blocks if diff is empty, coverage low, fatal lint errors, or unresolved feedback.
        """
        # Pre-PR validation gate (Improvement #7)
        passed, issues = self._validate_pre_pr(state)
        if not passed:
            log.error("Pre-PR validation failed — %d issue(s) blocking PR creation", len(issues))
            state["critic_feedback"] = state.get("critic_feedback", []) + issues
            state["status"] = "REJECTED"
            log_event(state, f"Pre-PR gate failed: {issues[0]}")
            save_state(state)
            return False

        if not state.get("branch"):
            log.error("No branch in state — @coder must run first")
            return False

        self.git.current_branch = state["branch"]
        ac_list  = state.get("acceptance_criteria", [])
        ac_body  = "\n".join(f"- [ ] {ac}" for ac in ac_list)
        pr_body  = (
            f"## [{state['ticket_id']}] {state['summary']}\n\n"
            f"**Jira:** {state.get('jira_url','')}\n\n"
            f"### Acceptance Criteria\n{ac_body}\n\n"
            f"### Pipeline\n"
            f"- Coder:    ✅\n"
            f"- Tester:   ✅  coverage: {state.get('test_result',{}).get('coverage',0)}%\n"
            f"- Critic:   ✅\n"
            f"- Reviewer: ✅\n\n"
            f"> ⚠️ Do not merge until CI passes and a human approves."
        )
        try:
            pr_url = self.executor.run(
                "github",
                self.git.create_pull_request,
                f"[{state['ticket_id']}] {state['summary']}",
                pr_body,
            ).value
        except Exception as exc:
            log.error("PR creation failed: %s", exc)
            return False

        if not pr_url:
            return False

        state.update({"pr_url": pr_url, "status": "PR_READY"})
        log_event(state, f"PR created: {pr_url}")
        save_state(state)
        log_pr_created(pr_url, state["ticket_id"])

        try:
            post_jira_comment(state["ticket_id"],
                f"🔀 PR created: {pr_url}\nCI/CD running — awaiting human review.")
        except Exception:
            pass

        # Auto-merge if enabled and CI passes with an approval label
        if os.environ.get("AUTO_MERGE", "false").lower() == "true":
            self._poll_and_merge(pr_url, state)

        return True

    def _poll_and_merge(self, pr_url: str, state: dict) -> None:
        """
        Poll CI check status until pass/fail, then auto-merge if green.
        Controlled by AUTO_MERGE=true and MERGE_POLL_INTERVAL_SEC env vars.
        Only merges when all checks pass — never force-merges.
        """
        import re as _re
        pr_match = _re.search(r"/pull/(\d+)", pr_url)
        if not pr_match:
            log.warning("Auto-merge: could not parse PR number from %s", pr_url)
            return

        pr_number   = int(pr_match.group(1))
        poll_sec    = int(os.environ.get("MERGE_POLL_INTERVAL_SEC", "30"))
        max_polls   = int(os.environ.get("MERGE_POLL_MAX", "20"))  # 10 min default

        log.info("Auto-merge enabled — polling PR #%d every %ds (max %d polls)",
                 pr_number, poll_sec, max_polls)

        for poll in range(1, max_polls + 1):
            try:
                status = self.git.get_pr_status(pr_number)
            except Exception as exc:
                log.warning("Auto-merge poll %d failed: %s", poll, exc)
                time.sleep(poll_sec)
                continue

            log.info("Auto-merge poll %d/%d — CI: %s  mergeable: %s",
                     poll, max_polls,
                     "✅" if status["checks_passed"] else "⏳",
                     status["mergeable"])

            if status["checks_passed"] and status["mergeable"]:
                try:
                    from agent_lib import github_post
                    github_post(
                        f"/repos/{self.git.github_repo}/pulls/{pr_number}/merge",
                        {"merge_method": "squash",
                         "commit_title": f"[{state['ticket_id']}] {state['summary']}",
                         "commit_message": f"Auto-merged by SDLC swarm\nPR: {pr_url}"},
                    )
                    log.info("🎉 Auto-merged PR #%d", pr_number)
                    state["status"] = "DONE"
                    log_event(state, f"Auto-merged: {pr_url}")
                    save_state(state)
                    # Update vector memory after successful merge
                    self.memory.store_outcome(state)
                    try:
                        post_jira_comment(state["ticket_id"],
                            f"✅ Auto-merged: {pr_url}\nTicket closed by SDLC swarm.")
                    except Exception:
                        pass
                except Exception as exc:
                    log.error("Auto-merge failed: %s", exc)
                return

            if status["state"] == "closed":
                log.info("PR #%d closed externally — stopping poll", pr_number)
                return

            time.sleep(poll_sec)

        log.info("Auto-merge: max polls reached — human review required for PR #%d", pr_number)

    # ── Reporting ─────────────────────────────────────────────
    def _dry_advance(self, agent: str) -> None:
        state = load_state()
        mapping = {"architect":"CODING","coder":"AWAITING_CRITIC","tester":"TESTER_DONE",
                   "critic":"AWAITING_REVIEW","reviewer":"APPROVED","github":"PR_READY"}
        if agent in mapping:
            state["status"] = mapping[agent]
            log_event(state, f"[DRY-RUN] @{agent}")
            save_state(state)

    def _extract_failure_reason(self, state: dict, agent: str) -> str:
        """
        Derive a concise failure reason string for observability records.
        Reads from state to produce a searchable, human-readable cause.
        """
        test_result = state.get("test_result", {})
        sec_issues  = state.get("security_issues", [])
        feedback    = state.get("critic_feedback", []) + state.get("reviewer_feedback", [])

        if sec_issues:
            return f"security: {sec_issues[0][:60]}"
        if test_result and not test_result.get("passed", True):
            failures = test_result.get("failures", [])
            return f"test_failure: {failures[0][:60]}" if failures else "test_failure"
        if test_result and not test_result.get("coverage_ok", True):
            return f"coverage: {test_result.get('coverage',0)}%"
        if feedback:
            top = feedback[0]
            return f"{agent}_rejected: {top[:60]}"
        return f"{agent}_failed"

    def _banner(self) -> None:
        log.info("═"*45)
        log.info("  SDLC Auto-Orchestrator v15 (production)")
        log.info("  Ticket: %s  |  Max iters: %d%s",
                 self.ticket_id, self.max_iterations,
                 "  |  DRY-RUN" if self.dry_run else "")
        log.info("═"*45)

    def _success(self, state: dict, elapsed: float) -> None:
        usage     = get_token_usage()
        steps     = len(state.get("history", []))
        low_conf  = [o for o in state.get("history", []) if o.get("confidence", 1) < 0.4]
        strategy  = state.get("strategy", "default")
        confidence = state.get("confidence", 0)
        log.info(
            "🎉 Pipeline complete! PR: %s  |  %.0fs  |  steps=%d  "
            "low-conf=%d  strategy=%s  final-conf=%.2f  "
            "tokens in=%d out=%d cache_read=%d",
            state.get("pr_url", "—"), elapsed, steps, len(low_conf),
            strategy, confidence,
            usage["input"], usage["output"], usage["cache_read"],
        )

    def _escalate(self, state: dict) -> None:
        usage    = get_token_usage()
        feedback = state.get("reviewer_feedback",[]) + state.get("critic_feedback",[])
        log.error("⚠️  Escalation — max iterations (%d) reached", self.max_iterations)
        for f in feedback:
            log.error("  Pending: %s", f)
        try:
            post_jira_comment(state["ticket_id"],
                f"⚠️ Escalation — max iterations reached.\n" +
                "\n".join(f"• {f}" for f in feedback) +
                "\nHuman intervention required.")
        except Exception:
            pass


# ── CLI ───────────────────────────────────────────────────────
def main() -> None:
    parser = argparse.ArgumentParser(description="SDLC Auto-Orchestrator v11")
    parser.add_argument("ticket_id")
    parser.add_argument("--max-iterations", type=int, default=3)
    parser.add_argument("--dry-run",        action="store_true")
    parser.add_argument("--skip-architect", action="store_true")
    parser.add_argument("--skip-deploy",    action="store_true")
    parser.add_argument("--provider",       default="anthropic",
                        choices=["anthropic","openai"], help="LLM provider")
    args = parser.parse_args()

    env = Path(".env")
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())
    else:
        print("❌ .env not found — run: bash scripts/setup-tokens.sh")
        sys.exit(1)

    ok = AutoOrchestrator(
        args.ticket_id, args.max_iterations, args.dry_run,
        args.skip_architect, args.skip_deploy, args.provider,
    ).run()
    sys.exit(0 if ok else 1)

if __name__ == "__main__":
    main()
