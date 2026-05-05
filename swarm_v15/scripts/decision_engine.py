#!/usr/bin/env python3
"""
decision_engine.py — Condition-based dynamic routing (v11)

Replaces static STATUS_TO_AGENT lookup with a rule-evaluated decision engine.
Each rule inspects live state (scores, failure counts, error types) and returns
the next agent to run. Rules are evaluated in priority order; first match wins.

Implements improvements #1 (Decision-Based Orchestrator) and #4 (Intelligent
Retry System) from the swarm improvements guide.

Usage:
    from decision_engine import DecisionEngine
    engine = DecisionEngine()
    next_agent, reason = engine.decide(state)
    # → ("debugger", "test_failure_count=2 exceeds threshold")
"""
from __future__ import annotations
from dataclasses import dataclass
from typing import Callable

from logger import get_logger

log = get_logger("decision_engine")

# ── Thresholds (overridable via env) ─────────────────────────
import os
REVIEW_SCORE_THRESHOLD  = float(os.environ.get("REVIEW_SCORE_THRESHOLD",  "0.7"))
CRITIC_SCORE_THRESHOLD  = float(os.environ.get("CRITIC_SCORE_THRESHOLD",  "0.6"))
COVERAGE_THRESHOLD      = int(os.environ.get("COVERAGE_THRESHOLD",        "80"))
MAX_TEST_FAIL_RETRIES   = int(os.environ.get("MAX_TEST_FAIL_RETRIES",      "2"))
MAX_LINT_RETRIES        = int(os.environ.get("MAX_LINT_RETRIES",           "1"))


@dataclass
class Decision:
    agent:  str
    reason: str
    urgent: bool = False   # True → log at WARNING level


# ── Rule type ─────────────────────────────────────────────────
Rule = Callable[[dict], Decision | None]   # returns None → rule does not match


class DecisionEngine:
    """
    Evaluates a prioritised rule chain against the current pipeline state
    and returns the next agent to dispatch plus a human-readable reason.

    Rule priority (highest first):
      1. Terminal states (DONE / PR_READY)
      2. Escalation guard (max iterations)
      3. Failure-specific specialist routing (debugger / formatter / dep-fixer)
      4. Score-based routing (low critic score → re-critique, low review → Opus reviewer)
      5. Coverage failures → targeted test fix
      6. Standard DAG progression
    """

    def __init__(self) -> None:
        # Rules evaluated in order — first non-None result wins
        self._rules: list[tuple[str, Rule]] = [
            ("terminal",          self._rule_terminal),
            ("memory_known_fail", self._rule_memory_known_failure),
            ("low_confidence",    self._rule_low_confidence),
            ("lint_failure",      self._rule_lint_failure),
            ("build_failure",     self._rule_build_failure),
            ("test_failure",      self._rule_test_failure),
            ("coverage_failure",  self._rule_coverage_failure),
            ("low_critic_score",  self._rule_low_critic_score),
            ("low_review_score",  self._rule_low_review_score),
            ("security_issues",   self._rule_security_issues),
            ("perf_regression",   self._rule_perf_regression),
            ("critic_mandatory",  self._rule_critic_mandatory),
            ("dag_progression",   self._rule_dag),
        ]

    def decide(self, state: dict) -> tuple[str, str]:
        """
        Evaluate all rules against state and return (agent, reason).
        Raises RuntimeError if no rule matches (configuration error).
        """
        for rule_name, rule_fn in self._rules:
            decision = rule_fn(state)
            if decision is not None:
                level = log.warning if decision.urgent else log.info
                level("Decision [%s]: @%s — %s", rule_name, decision.agent, decision.reason)
                return decision.agent, decision.reason

        raise RuntimeError(
            f"No decision rule matched state status='{state.get('status')}'. "
            "Add a rule to decision_engine.py or extend PIPELINE_DAG."
        )

    # ── Rules ────────────────────────────────────────────────

    def _rule_terminal(self, state: dict) -> Decision | None:
        """Pipeline is complete — no next agent."""
        if state.get("status") in ("PR_READY", "DONE"):
            return Decision("__terminal__", "pipeline complete")
        return None

    def _rule_lint_failure(self, state: dict) -> Decision | None:
        """
        Route to formatter agent when critic feedback contains lint/style errors.
        Cap at MAX_LINT_RETRIES to avoid infinite format loops.
        """
        if state.get("status") != "REJECTED":
            return None
        feedback = " ".join(state.get("critic_feedback", [])).lower()
        lint_keywords = ("lint", "flake8", "eslint", "prettier", "style", "pep8",
                         "indentation", "trailing whitespace", "line length")
        if not any(kw in feedback for kw in lint_keywords):
            return None
        retries = state.get("lint_retry_count", 0)
        if retries >= MAX_LINT_RETRIES:
            return Decision(
                "coder",
                f"lint retry limit ({MAX_LINT_RETRIES}) reached — routing to coder",
                urgent=True,
            )
        state["lint_retry_count"] = retries + 1
        return Decision("formatter", f"lint/style errors detected (retry {retries+1}/{MAX_LINT_RETRIES})")

    def _rule_build_failure(self, state: dict) -> Decision | None:
        """Route to dependency-fixer agent on import/module/build errors."""
        if state.get("status") != "REJECTED":
            return None
        feedback = " ".join(
            state.get("critic_feedback", []) + state.get("test_result", {}).get("failures", [])
        ).lower()
        build_keywords = ("modulenotfounderror", "importerror", "cannot find module",
                          "dependency", "package not found", "no module named",
                          "build failed", "compilation error", "classpath")
        if any(kw in feedback for kw in build_keywords):
            return Decision("dep_fixer", "build/import failure detected — routing to dependency fixer")
        return None

    def _rule_test_failure(self, state: dict) -> Decision | None:
        """
        Route to debugger agent when tests fail repeatedly.
        First failure → coder retry (standard).
        2nd+ failure → debugger (specialised root-cause analysis).
        """
        if state.get("status") != "REJECTED":
            return None
        test_result = state.get("test_result", {})
        if not test_result or test_result.get("passed", True):
            return None
        fail_count = state.get("test_fail_count", 0) + 1
        state["test_fail_count"] = fail_count
        if fail_count >= MAX_TEST_FAIL_RETRIES:
            return Decision(
                "debugger",
                f"tests failed {fail_count}x — escalating to @debugger for root-cause analysis",
                urgent=True,
            )
        return Decision("coder", f"test failure (attempt {fail_count}) — retrying coder")

    def _rule_coverage_failure(self, state: dict) -> Decision | None:
        """Route back to coder with a coverage-specific prompt when coverage is low."""
        if state.get("status") != "REJECTED":
            return None
        test_result = state.get("test_result", {})
        coverage    = test_result.get("coverage", 100)
        if test_result.get("passed", True) and coverage < COVERAGE_THRESHOLD:
            gap = COVERAGE_THRESHOLD - coverage
            state.setdefault("critic_feedback", []).append(
                f"Coverage {coverage}% is {gap}% below the {COVERAGE_THRESHOLD}% threshold. "
                "Add unit tests for the new code paths."
            )
            return Decision("coder", f"coverage {coverage}% < {COVERAGE_THRESHOLD}% — adding tests")
        return None

    def _rule_low_critic_score(self, state: dict) -> Decision | None:
        """
        If the critic returned a numeric quality score below threshold,
        route back to coder with critic feedback pre-loaded.
        """
        score = state.get("critic_score")
        if score is None or state.get("status") != "AWAITING_REVIEW":
            return None
        if float(score) < CRITIC_SCORE_THRESHOLD:
            return Decision(
                "coder",
                f"critic score {score:.2f} < threshold {CRITIC_SCORE_THRESHOLD} — "
                "reworking implementation",
                urgent=True,
            )
        return None

    def _rule_low_review_score(self, state: dict) -> Decision | None:
        """
        If reviewer returned a score below threshold, escalate to Opus model
        by setting the model_override flag and re-routing to reviewer.
        """
        score = state.get("review_score")
        if score is None:
            return None
        if float(score) < REVIEW_SCORE_THRESHOLD and not state.get("review_model_escalated"):
            state["review_model_escalated"] = True
            state["model_override"] = {"reviewer": "claude-opus-4-5"}
            return Decision(
                "reviewer",
                f"review score {score:.2f} < {REVIEW_SCORE_THRESHOLD} — "
                "escalating to Opus reviewer",
                urgent=True,
            )
        return None

    def _rule_security_issues(self, state: dict) -> Decision | None:
        """Route to coder for security fixes before allowing reviewer progression."""
        issues = state.get("security_issues", [])
        if issues and state.get("status") == "REJECTED":
            return Decision(
                "coder",
                f"{len(issues)} security issue(s) must be fixed before review",
                urgent=True,
            )
        return None

    def _rule_perf_regression(self, state: dict) -> Decision | None:
        """Route to performance agent when perf metrics regress."""
        perf = state.get("perf_result", {})
        if perf.get("regressed"):
            return Decision(
                "perf_agent",
                f"performance regression detected: {perf.get('details','see perf_result')}",
                urgent=True,
            )
        return None

    def _rule_memory_known_failure(self, state: dict) -> Decision | None:
        """
        Memory-informed routing (Improvement #4).
        If similar past cases all escalated on this failure pattern,
        skip the normal retry loop and go straight to debugger or recovery.
        Prevents the pipeline from repeatedly hitting the same wall.
        """
        if state.get("status") != "REJECTED":
            return None
        iteration = state.get("iteration", 0)
        if iteration < 2:
            return None   # give normal retry a chance first

        try:
            from memory import AgentMemory
            mem          = AgentMemory()
            ticket_type  = state.get("ticket_type", "task")
            summary      = state.get("summary", "")
            query        = f"{ticket_type}: {summary}"
            similar      = mem.search_similar_cases(query, top_k=5)
            escalated    = [c for c in similar if not c.get("resolved", True)]
            resolved     = [c for c in similar if c.get("resolved", False)]
            if not similar:
                return None

            escalation_rate = len(escalated) / len(similar)

            # If >60% of similar past cases escalated, skip retry and go to debugger
            if escalation_rate > 0.6 and iteration >= 2:
                log.warning(
                    "Memory: %.0f%% of %d similar cases escalated — "
                    "routing to @debugger to avoid same fate",
                    escalation_rate * 100, len(similar),
                )
                return Decision(
                    "debugger",
                    f"memory: {escalation_rate:.0%} escalation rate on similar tickets — "
                    "skipping standard retry",
                    urgent=True,
                )

            # If similar cases were resolved, inject their fix patterns as feedback
            if resolved:
                fix_hints = [
                    c["description"] for c in resolved
                    if "FIXED" in c.get("description", "")
                ][:3]
                if fix_hints:
                    state.setdefault("critic_feedback", []).extend(
                        [f"[Memory hint] {h}" for h in fix_hints]
                    )
                    log.info("Memory: injected %d fix hints from similar resolved cases", len(fix_hints))
        except Exception as exc:
            log.debug("Memory rule failed (non-critical): %s", exc)

        return None   # no override — proceed normally

    def _rule_low_confidence(self, state: dict) -> Decision | None:
        """
        Confidence-based routing (guide: confidence gate).
        When the observe step reports confidence < 0.3, trigger an early
        recovery call rather than burning remaining iterations.
        Skipped when strategy="minimal" to avoid thrash on scoped-down tickets.
        """
        confidence = state.get("_confidence", 1.0)
        iteration  = state.get("iteration", 0)
        status     = state.get("status", "")
        strategy   = state.get("strategy", "default")

        # Minimal strategy: don't interrupt for low confidence — trust the scoped impl
        if strategy == "minimal":
            return None

        if confidence < 0.3 and status == "REJECTED" and iteration >= 2:
            return Decision(
                "recovery",
                f"confidence={confidence:.2f} below 0.3 after {iteration} iterations "
                f"[strategy={strategy}] — triggering early recovery analysis",
                urgent=True,
            )
        return None

    def _rule_critic_mandatory(self, state: dict) -> Decision | None:
        """
        Critic loop enforcement (Improvement #7).
        The critic MUST run and approve before the reviewer is dispatched.
        If the pipeline tries to advance to AWAITING_REVIEW without
        a recorded critic approval, this rule intercepts and re-routes
        back to the critic.

        Also enforces a minimum critic score threshold: if critic_score
        is set but below CRITIC_SCORE_THRESHOLD, reject even if approved=True
        (the LLM sometimes approves with a low score due to hedging).
        """
        status = state.get("status", "")
        if status != "AWAITING_REVIEW":
            return None

        # Check critic was actually run and approved this iteration's code
        critic_approved      = state.get("critic_approved", False)
        critic_iteration     = state.get("critic_iteration", -1)
        current_iteration    = state.get("iteration", 0)
        critic_score         = state.get("critic_score")
        commit_sha           = state.get("commit_sha", "")
        last_critiqued_sha   = state.get("_last_critiqued_sha", "")

        # Critic must have run against the CURRENT commit sha
        if commit_sha and last_critiqued_sha != commit_sha:
            log.warning(
                "Critic gate: critic has not reviewed current commit %s (reviewed: %s) "
                "— re-routing to critic",
                commit_sha[:8], last_critiqued_sha[:8] if last_critiqued_sha else "never",
            )
            state["status"] = "AWAITING_CRITIC"
            return Decision(
                "critic",
                f"critic gate: current commit {commit_sha[:8]} not yet reviewed",
                urgent=True,
            )

        # Critic must have approved
        if not critic_approved:
            log.warning("Critic gate: critic did not approve — re-routing to coder for fixes")
            state["status"] = "AWAITING_CRITIC"
            return Decision(
                "coder",
                "critic gate: critic blocked this iteration — addressing blocking feedback",
                urgent=True,
            )

        # Enforce minimum score even if approved=True
        if critic_score is not None and float(critic_score) < CRITIC_SCORE_THRESHOLD:
            log.warning(
                "Critic gate: approved=True but score=%.2f < threshold=%.2f — "
                "requiring rework",
                float(critic_score), CRITIC_SCORE_THRESHOLD,
            )
            state["critic_approved"] = False
            state["status"] = "REJECTED"
            state.setdefault("critic_feedback", []).append(
                f"Critic score {critic_score:.2f} is below the minimum threshold "
                f"{CRITIC_SCORE_THRESHOLD}. Improve code quality before resubmitting."
            )
            return Decision(
                "coder",
                f"critic gate: score {critic_score:.2f} below threshold — rework required",
                urgent=True,
            )

        return None   # critic gate passed — proceed to reviewer

    def _rule_dag(self, state: dict) -> Decision | None:
        """Standard DAG progression — fallback when no special conditions apply."""
        from auto_orchestrator import PIPELINE_DAG
        status = state.get("status", "ANALYSED")
        node   = PIPELINE_DAG.get(status)
        if node and node.get("agent"):
            return Decision(node["agent"], f"dag: {status} → @{node['agent']}")
        return None
