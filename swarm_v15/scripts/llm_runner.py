#!/usr/bin/env python3
"""
llm_runner.py — Real LLM API integration (Update #1)

Replaces dummy/mock agent calls with real OpenAI and Anthropic API calls.
Each agent has a dedicated runner that:
  1. Builds a structured prompt from ticket state + RAG context
  2. Calls the appropriate model
  3. Parses the structured response
  4. Updates agent-state.json

Supported providers:
  LLM_PROVIDER=anthropic   → Claude models (default)
  LLM_PROVIDER=openai      → GPT-4o / o1

Usage:
  from llm_runner import AgentRunner
  runner = AgentRunner()
  result = runner.run_agent("coder", state)
"""

from __future__ import annotations

import json
import os
import re
import sys
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))
from logger import get_logger
from agent_lib import load_state, save_state, log_event

log = get_logger("llm_runner")

# ─────────────────────────────────────────────────────────────
# Model config
# ─────────────────────────────────────────────────────────────

ANTHROPIC_API_URL = "https://api.anthropic.com/v1/messages"
OPENAI_API_URL    = "https://api.openai.com/v1/chat/completions"

# Canonical model IDs (update here only)
_SONNET = "claude-sonnet-4-5"
_OPUS   = "claude-opus-4-5"

AGENT_MODELS: dict[str, dict[str, str]] = {
    # agent_name → {anthropic: model, openai: model}
    # Architect & Reviewer use Opus for higher-quality design/approval decisions.
    # All others use Sonnet for cost efficiency.
    "orchestrator": {"anthropic": _SONNET, "openai": "gpt-4o"},
    "architect":    {"anthropic": _OPUS,   "openai": "gpt-4o"},
    "coder":        {"anthropic": _SONNET, "openai": "gpt-4o"},
    "tester":       {"anthropic": _SONNET, "openai": "gpt-4o"},
    "critic":       {"anthropic": _SONNET, "openai": "gpt-4o"},
    "reviewer":     {"anthropic": _OPUS,   "openai": "gpt-4o"},
    "github":       {"anthropic": _SONNET, "openai": "gpt-4o"},
    "deploy":       {"anthropic": _SONNET, "openai": "gpt-4o"},
    "planner":      {"anthropic": _SONNET, "openai": "gpt-4o"},
    "security":     {"anthropic": _SONNET, "openai": "gpt-4o"},
    "recovery":     {"anthropic": _OPUS,   "openai": "gpt-4o"},
}

MAX_TOKENS = 4096

# Token usage tracking (accumulates across all calls in a process)
_token_usage: dict[str, int] = {"input": 0, "output": 0, "cache_read": 0, "cache_write": 0}


def get_token_usage() -> dict[str, int]:
    """Return cumulative token usage for this process."""
    return dict(_token_usage)


# ─────────────────────────────────────────────────────────────
# Agent prompts
# ─────────────────────────────────────────────────────────────

def _build_system_prompt(agent: str) -> str:
    """Return the system prompt for each agent."""
    base = (
        "You are an expert software engineer working in an automated SDLC pipeline. "
        "You must respond ONLY with valid JSON matching the schema described. "
        "Do not include markdown fences, preamble, or any text outside the JSON object."
    )

    agent_rules = {
        "coder": (
            "You implement features and bug fixes. Write clean, production-quality code. "
            "Rules: single responsibility, intention-revealing names, no magic numbers, "
            "max 3 nesting levels, no silent exceptions, max 20 lines per function, "
            "max 3 parameters, no boolean flags, docstrings on public functions, "
            "no hardcoded secrets."
        ),
        "tester": (
            "You generate comprehensive tests. Every acceptance criterion must have at least "
            "one test. Use AAA pattern (Arrange/Act/Assert). "
            "Name tests: test_<what>_when_<condition>_returns_<expected>. "
            "No logic in tests. Named constants only."
        ),
        "critic": (
            "You perform code review for security and quality. Look for: injection risks, "
            "missing auth, unvalidated input, silent exceptions, hardcoded secrets, "
            "functions over 30 lines, magic numbers, deep nesting. "
            "Classify each finding as 'blocking' or 'suggestion'."
        ),
        "reviewer": (
            "You validate that every acceptance criterion is fully implemented and tested. "
            "For each AC state whether it is covered by implementation AND by tests. "
            "Approve only when all ACs have both."
        ),
        "architect": (
            "You design software solutions. Produce architecture diagrams in Mermaid, "
            "data models, API contracts, and file-level implementation guidance. "
            "Be specific about what the coder must create."
        ),
        "planner": (
            "You are a senior engineering lead who plans implementation work before coding begins. "
            "Break the ticket into concrete subtasks with dependency ordering. "
            "Identify every file that will need to change and why. "
            "Flag technical risks, unknowns, and edge cases the coder must handle. "
            "Define the execution strategy: which parts are risky and need extra care, "
            "which are straightforward, and what the recommended implementation order is."
        ),
    }

    rule = agent_rules.get(agent, "Complete your assigned task accurately.")
    return f"{base}\n\n{rule}"


def _build_user_prompt(agent: str, state: dict[str, Any], rag_context: str = "") -> str:
    """Build the user-facing prompt for an agent from ticket state."""
    ticket_id  = state.get("ticket_id", "")
    summary    = state.get("summary", "")
    description = state.get("description", "")[:800]
    ac_list    = state.get("acceptance_criteria", [])
    ac_text    = "\n".join(f"{i+1}. {ac}" for i, ac in enumerate(ac_list))
    feedback   = state.get("reviewer_feedback", []) + state.get("critic_feedback", [])
    iteration  = state.get("iteration", 0)

    base = f"""Ticket: {ticket_id}
Summary: {summary}
Description: {description}

Acceptance Criteria:
{ac_text}
"""

    if feedback:
        # Adaptive feedback: structured failure analysis instead of raw list
        failure_ctx = analyze_failure(state)
        if failure_ctx:
            base += (
                f"\n## ⚠️ Previous Attempt Failed (iteration {iteration})\n"
                f"**Failure type:** {failure_ctx.get('failure_type', 'unknown')}\n"
                f"**Root cause:** {failure_ctx.get('root_cause', '')}\n\n"
                f"**How to fix it:**\n{failure_ctx.get('fix_instruction', '')}\n"
            )
            if failure_ctx.get("context"):
                base += f"\n**Evidence:**\n```\n{failure_ctx['context']}\n```\n"
        else:
            # Fallback to plain list if analysis produces nothing
            fb_text = "\n".join(f"- {f}" for f in feedback)
            base += f"\nFeedback to address (iteration {iteration}):\n{fb_text}\n"

    # Inject similar past cases from memory (improvement #3)
    similar = state.get("_similar_cases_prompt", "")
    if similar:
        base += f"\n{similar}\n"

    # Inject accumulated pipeline insights (guide: state["insights"])
    insights = state.get("insights", [])
    if insights:
        recent = insights[-5:]  # only the most recent 5 to keep prompts focused
        base += "\n## 💡 Pipeline Insights (from this run)\n"
        base += "\n".join(f"- {i}" for i in recent) + "\n"

    if rag_context:
        base += f"\n{rag_context}\n"

    schemas = {
        "coder": """
Respond with JSON:
{
  "files_created": [{"path": "str", "content": "str"}],
  "files_modified": [{"path": "str", "content": "str"}],
  "commit_message": "str",
  "summary": "str"
}""",
        "tester": """
Respond with JSON:
{
  "test_files": [{"path": "str", "content": "str"}],
  "coverage_estimate": 0-100,
  "acs_covered": ["AC text"],
  "summary": "str"
}""",
        "critic": """
Respond with JSON:
{
  "approved": true|false,
  "score": 0.0-1.0,
  "comments": [
    {"severity": "blocking|suggestion", "file": "str", "line": 0, "comment": "str"}
  ],
  "summary": "str"
}""",
        "reviewer": """
Respond with JSON:
{
  "approved": true|false,
  "score": 0.0-1.0,
  "ac_coverage": {
    "<ac text>": {"covered": true|false, "has_test": true|false, "notes": "str"}
  },
  "comments": [{"severity": "blocking", "file": "str", "comment": "str"}],
  "summary": "str"
}""",
        "architect": """
Respond with JSON:
{
  "architecture_diagram": "mermaid flowchart string",
  "sequence_diagram": "mermaid sequenceDiagram string",
  "files_to_create": [{"path": "str", "purpose": "str"}],
  "files_to_modify": [{"path": "str", "changes": "str"}],
  "key_functions": [{"name": "str", "signature": "str", "purpose": "str"}],
  "summary": "str"
}""",
        "orchestrator": """
Respond with JSON:
{
  "ticket_type": "story|bug|task|spike|refactor",
  "next_agent": "architect|coder|tester|critic|reviewer|github|deploy",
  "reason": "str",
  "acceptance_criteria": ["str"]
}""",
        "planner": """
Respond with JSON:
{
  "complexity": "S|M|L|XL",
  "effort_points": 1-13,
  "execution_strategy": "str — overall approach and recommended order",
  "subtasks": [
    {
      "id": "ST-1",
      "description": "str",
      "depends_on": ["ST-id"],
      "estimated_lines": 0,
      "risk": "low|medium|high"
    }
  ],
  "impacted_files": [
    {"path": "str", "change_type": "create|modify|delete", "reason": "str"}
  ],
  "file_dependencies": [
    {"file": "str", "depends_on": "str", "reason": "str"}
  ],
  "risks": [
    {"description": "str", "severity": "low|medium|high", "mitigation": "str"}
  ],
  "unknowns": ["str"],
  "recommended_implementation_order": ["ST-id"],
  "summary": "str"
}""",
    }

    # Flow-specific agent hints (e.g. "refactor: focus on quality not features")
    agent_hint = state.get(f"_agent_hint_{agent}", "")
    if agent_hint:
        base += f"\n## 📋 Agent Instruction for this ticket type\n{agent_hint}\n"

    # Active strategy hint (guide: state["strategy"])
    strategy = state.get("strategy", "default")
    if strategy != "default":
        strategy_labels = {
            "debug":   "🔍 DEBUG MODE: Perform root-cause analysis before writing any code.",
            "opus":    "🧠 HIGH-QUALITY MODE: This is a difficult ticket. Be thorough and precise.",
            "minimal": "⚡ MINIMAL MODE: Produce the smallest correct implementation only.",
        }
        strategy_label = strategy_labels.get(strategy, f"Strategy: {strategy}")
        base += f"\n## Active Strategy\n{strategy_label}\n"

    schema = schemas.get(agent, '{"result": "str", "summary": "str"}')
    return base + schema


# ─────────────────────────────────────────────────────────────
# LLM clients
# ─────────────────────────────────────────────────────────────

def _call_anthropic(model: str, system: str, user: str) -> str:
    """
    Call the Anthropic Messages API with prompt caching enabled.
    Returns the text content of the first content block.
    Updates global token usage counters.

    Raises:
        RuntimeError: On HTTP error or missing API key.
        EnvironmentError: If ANTHROPIC_API_KEY is not set.
    """
    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    if not api_key:
        raise EnvironmentError(
            "ANTHROPIC_API_KEY not set — run: bash scripts/setup-tokens.sh"
        )

    # Use cache_control on the system prompt so repeated agent calls
    # (e.g. coder retry) benefit from prompt caching and reduce cost.
    payload = {
        "model":      model,
        "max_tokens": MAX_TOKENS,
        "system": [
            {
                "type": "text",
                "text": system,
                "cache_control": {"type": "ephemeral"},
            }
        ],
        "messages": [{"role": "user", "content": user}],
    }

    if _cache_enabled():
        ck = _cache_key(model, system, user)
        if ck in _response_cache:
            log.debug("Cache hit for %s", model)
            return _response_cache[ck]

    req = urllib.request.Request(
        ANTHROPIC_API_URL,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type":        "application/json",
            "x-api-key":           api_key,
            "anthropic-version":   "2023-06-01",
            "anthropic-beta":      "prompt-caching-2024-07-31",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())

        # Track token usage
        usage = data.get("usage", {})
        _token_usage["input"]       += usage.get("input_tokens", 0)
        _token_usage["output"]      += usage.get("output_tokens", 0)
        _token_usage["cache_read"]  += usage.get("cache_read_input_tokens", 0)
        _token_usage["cache_write"] += usage.get("cache_creation_input_tokens", 0)

        content = data.get("content", [])
        if not content or content[0].get("type") != "text":
            raise RuntimeError(f"Unexpected Anthropic response shape: {str(data)[:200]}")
        result_text = content[0]["text"]
        if _cache_enabled():
            _response_cache[_cache_key(model, system, user)] = result_text
        return result_text

    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:400]
        raise RuntimeError(
            f"Anthropic API error {exc.code} ({model}): {detail}"
        ) from exc


def _call_openai(model: str, system: str, user: str) -> str:
    """
    Call the OpenAI Chat Completions API.
    Returns the assistant message content.
    Updates global token usage counters.

    Raises:
        RuntimeError: On HTTP error.
        EnvironmentError: If OPENAI_API_KEY is not set.
    """
    api_key = os.environ.get("OPENAI_API_KEY", "")
    if not api_key:
        raise EnvironmentError(
            "OPENAI_API_KEY not set — add it to .env"
        )

    payload = {
        "model":      model,
        "max_tokens": MAX_TOKENS,
        "seed":       42,           # deterministic outputs for easier debugging
        "messages": [
            {"role": "system", "content": system},
            {"role": "user",   "content": user},
        ],
        "response_format": {"type": "json_object"},
    }

    req = urllib.request.Request(
        OPENAI_API_URL,
        data=json.dumps(payload).encode(),
        headers={
            "Content-Type":  "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req) as resp:
            data = json.loads(resp.read())

        # Track token usage
        usage = data.get("usage", {})
        _token_usage["input"]  += usage.get("prompt_tokens", 0)
        _token_usage["output"] += usage.get("completion_tokens", 0)

        return data["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:400]
        raise RuntimeError(f"OpenAI API error {exc.code} ({model}): {detail}") from exc


# ─────────────────────────────────────────────────────────────
# Response parser
# ─────────────────────────────────────────────────────────────

def _parse_response(raw: str) -> dict[str, Any]:
    """
    Parse JSON from LLM response.
    Handles:
      - ```json ... ``` fences (some models add them despite instructions)
      - Trailing commas (common LLM mistake)
      - Leading/trailing whitespace and BOM characters

    Raises:
        ValueError: If the response cannot be parsed as JSON.
    """
    text = raw.strip().lstrip("\ufeff")

    # Strip ```json ... ``` or ``` ... ``` fences
    text = re.sub(r"^```(?:json)?\s*\n?", "", text, flags=re.MULTILINE)
    text = re.sub(r"\n?```\s*$",          "", text, flags=re.MULTILINE)
    text = text.strip()

    # Remove trailing commas before } or ] (common LLM mistake)
    text = re.sub(r",\s*([}\]])", r"\1", text)

    try:
        return json.loads(text)
    except json.JSONDecodeError as exc:
        # Last resort: grab the first { ... } block from the raw response
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(0))
            except json.JSONDecodeError:
                pass
        log.error("LLM returned non-JSON response (first 300 chars): %s", raw[:300])
        raise ValueError(
            f"Could not parse LLM response as JSON: {exc}\n"
            f"Raw response (first 200 chars): {raw[:200]}"
        ) from exc


# ─────────────────────────────────────────────────────────────
# AgentRunner
# ─────────────────────────────────────────────────────────────


# ─────────────────────────────────────────────────────────────
# Adaptive Feedback Analysis (Improvement #2)
# ─────────────────────────────────────────────────────────────

def analyze_failure(state: dict[str, Any]) -> dict[str, str]:
    """
    Analyse what went wrong in the previous iteration and produce a structured
    failure context that is injected directly into the next agent's prompt.

    This replaces naive "Feedback to address:" with targeted instructions
    that explain *what* failed, *why*, and *how* to fix it specifically.

    Args:
        state: Current pipeline state containing feedback, test results,
               iteration count, and pipeline log.

    Returns:
        Dict with keys:
          failure_type   — category of failure (e.g. "test_failure", "lint")
          root_cause     — human-readable diagnosis
          fix_instruction— specific directive for the next agent
          context        — supporting evidence (test output, lint output, etc.)
    """
    feedback   = state.get("reviewer_feedback", []) + state.get("critic_feedback", [])
    test_result = state.get("test_result", {})
    iteration  = state.get("iteration", 0)
    pipeline_log = state.get("pipeline_log", [])
    security_issues = state.get("security_issues", [])
    perf_result = state.get("perf_result", {})

    if not feedback and not test_result and not security_issues:
        return {}

    # ── Classify failure type ────────────────────────────────
    fb_text = " ".join(feedback).lower()

    if security_issues:
        return {
            "failure_type":    "security_violation",
            "root_cause":      f"{len(security_issues)} security issue(s) detected by scan",
            "fix_instruction": (
                "Fix ALL security issues before proceeding. "
                "Do not hardcode credentials, tokens, or secrets. "
                "Use environment variables or a secrets manager instead."
            ),
            "context": "\n".join(security_issues[:5]),
        }

    if test_result and not test_result.get("passed", True):
        failures = test_result.get("failures", [])
        fail_summary = "\n".join(f"  - {f}" for f in failures[:8])
        coverage = test_result.get("coverage", 0)
        return {
            "failure_type":    "test_failure",
            "root_cause":      (
                f"{len(failures)} test(s) failed on iteration {iteration}. "
                f"Coverage: {coverage}%."
            ),
            "fix_instruction": (
                f"Fix the following failing tests. Do NOT rewrite tests — "
                f"fix the implementation to make them pass:\n{fail_summary}"
            ),
            "context": fail_summary,
        }

    if test_result and not test_result.get("coverage_ok", True):
        coverage  = test_result.get("coverage", 0)
        threshold = state.get("coverage_threshold", 80)
        return {
            "failure_type":    "coverage_failure",
            "root_cause":      f"Coverage {coverage}% is below the {threshold}% threshold",
            "fix_instruction": (
                f"Add unit tests to raise coverage above {threshold}%. "
                "Focus on uncovered branches in the new code. "
                "Use the AAA pattern (Arrange/Act/Assert)."
            ),
            "context": f"Current coverage: {coverage}% | Required: {threshold}%",
        }

    if perf_result and perf_result.get("regressed"):
        return {
            "failure_type":    "performance_regression",
            "root_cause":      perf_result.get("details", "benchmark regression detected"),
            "fix_instruction": (
                "Optimise the implementation to restore benchmark performance. "
                "Profile the hot paths and reduce unnecessary allocations or I/O."
            ),
            "context": perf_result.get("details", ""),
        }

    if any(kw in fb_text for kw in ("lint", "flake8", "eslint", "pep8", "style", "indentation")):
        lint_items = [f for f in feedback
                      if any(kw in f.lower() for kw in ("lint","flake8","eslint","pep8","style"))]
        return {
            "failure_type":    "lint_failure",
            "root_cause":      f"{len(lint_items)} lint/style violation(s) on iteration {iteration}",
            "fix_instruction": (
                "Fix ALL lint violations listed below. "
                "Do not introduce new violations. "
                "Run black/flake8/eslint mentally before responding:\n" +
                "\n".join(f"  - {i}" for i in lint_items[:10])
            ),
            "context": "\n".join(lint_items[:10]),
        }

    if any(kw in fb_text for kw in ("import", "module", "dependency", "package not found")):
        dep_items = [f for f in feedback if any(kw in f.lower()
                     for kw in ("import","module","dependency","package"))]
        return {
            "failure_type":    "dependency_failure",
            "root_cause":      "Missing imports or undeclared dependencies",
            "fix_instruction": (
                "Add the missing packages to requirements.txt / package.json. "
                "Ensure all imports resolve at runtime:\n" +
                "\n".join(f"  - {i}" for i in dep_items[:5])
            ),
            "context": "\n".join(dep_items[:5]),
        }

    # Generic reviewer / critic rejection
    blocking = [f for f in feedback if f]
    recent_events = [e.get("event","") for e in pipeline_log[-5:]]
    return {
        "failure_type":    "review_rejection",
        "root_cause":      (
            f"Reviewer/critic rejected on iteration {iteration}. "
            f"{len(blocking)} blocking issue(s) remain unresolved."
        ),
        "fix_instruction": (
            "Address EVERY blocking issue below precisely. "
            "Do not skip or partially fix any item. "
            "Each item must be fully resolved before resubmitting:\n" +
            "\n".join(f"  {i+1}. {fb}" for i, fb in enumerate(blocking[:10]))
        ),
        "context": "\n".join(recent_events),
    }

@dataclass
class AgentResult:
    agent:    str
    success:  bool
    parsed:   dict[str, Any]
    raw:      str
    model:    str
    provider: str


class AgentRunner:
    """
    Runs a named agent against the current ticket state using real LLM APIs.

    Usage:
        runner = AgentRunner()
        result = runner.run_agent("coder", state)
        if result.success:
            apply_coder_result(result.parsed, state)
    """

    def __init__(self) -> None:
        self.provider = os.environ.get("LLM_PROVIDER", "anthropic").lower()
        log.info("AgentRunner initialised — provider: %s", self.provider)

    def run_agent(
        self,
        agent:       str,
        state:       dict[str, Any],
        rag_context: str = "",
    ) -> AgentResult:
        """
        Run a named agent against the ticket state.

        Args:
            agent:       One of: orchestrator, architect, coder, tester,
                         critic, reviewer, github, deploy
            state:       Current pipeline state dict.
            rag_context: Optional RAG context string to inject into the prompt.

        Returns:
            AgentResult with parsed JSON and success flag.
        """
        model_map = AGENT_MODELS.get(agent, AGENT_MODELS["coder"])
        model     = model_map.get(self.provider, model_map["anthropic"])
        # Confidence-based model escalation (improvement #11):
        # DecisionEngine sets state["model_override"] = {"agent": "model-id"}
        # when a low review/critic score warrants a more capable model.
        override = (state or {}).get("model_override", {})
        if agent in override:
            model = override[agent]
            log.info("Model override for @%s → %s", agent, model)

        system = _build_system_prompt(agent)
        user   = _build_user_prompt(agent, state, rag_context)

        log.info("Running @%s with %s/%s", agent, self.provider, model)

        try:
            if self.provider == "openai":
                raw = _call_openai(model, system, user)
            else:
                raw = _call_anthropic(model, system, user)

            parsed  = _parse_response(raw)
            log.info("@%s completed successfully", agent)
            return AgentResult(agent=agent, success=True,
                               parsed=parsed, raw=raw,
                               model=model, provider=self.provider)

        except (RuntimeError, ValueError, EnvironmentError) as exc:
            log.error("@%s failed: %s", agent, exc)
            return AgentResult(agent=agent, success=False,
                               parsed={}, raw=str(exc),
                               model=model, provider=self.provider)

    def apply_result(self, result: AgentResult, state: dict[str, Any]) -> None:
        """
        Apply the parsed LLM result to pipeline state.
        Writes generated files to disk for coder/tester/architect.
        Updates state fields for all agents.
        """
        if not result.success:
            return

        p     = result.parsed
        agent = result.agent

        if agent == "coder":
            self._write_files(p.get("files_created", []))
            self._write_files(p.get("files_modified", []))
            state["coder_summary"]  = p.get("summary", "")
            state["commit_message"] = p.get("commit_message", f"feat: implement {state.get('ticket_id')}")
            state["status"]         = "AWAITING_CRITIC"

        elif agent == "tester":
            self._write_files(p.get("test_files", []))
            state["tester_coverage"] = p.get("coverage_estimate", 0)
            state["acs_covered"]     = p.get("acs_covered", [])
            state["status"]          = "TESTER_DONE"

        elif agent == "critic":
            blocking = [c for c in p.get("comments", []) if c.get("severity") == "blocking"]
            state["critic_passed"]        = len(blocking) == 0
            state["critic_feedback"]      = [c["comment"] for c in blocking]
            state["critic_approved"]      = len(blocking) == 0
            state["critic_iteration"]     = state.get("iteration", 0)
            # Sync numeric quality signal for is_goal_achieved() (Improvement #2)
            if "score" in p:
                state["critic_score"] = float(p["score"])
            state["_last_critiqued_sha"]  = state.get("commit_sha", "")
            state["status"]               = "AWAITING_REVIEW" if not blocking else "REJECTED"

        elif agent == "reviewer":
            blocking = [c for c in p.get("comments", []) if c.get("severity") == "blocking"]
            # Sync numeric quality signal for is_goal_achieved() (Improvement #2)
            if "score" in p:
                state["review_score"] = float(p["score"])
            elif p.get("approved") and not blocking:
                state["review_score"] = state.get("review_score") or 1.0  # assume pass if no score
            if p.get("approved") and not blocking:
                state["status"]           = "APPROVED"
                state["reviewer_feedback"]= []
                state["review_result"]    = p
            else:
                state["status"]           = "REJECTED"
                state["reviewer_feedback"]= [c["comment"] for c in blocking]
                state["iteration"]        = state.get("iteration", 0) + 1

        elif agent == "architect":
            state["design"]  = p
            state["status"]  = "CODING"

        log_event(state, f"@{agent} applied result — status: {state.get('status')}")
        save_state(state)

    @staticmethod
    def _write_files(files: list[dict[str, str]]) -> None:
        """Write generated files to disk, creating parent directories as needed."""
        for f in files:
            path    = Path(f.get("path", ""))
            content = f.get("content", "")
            if not path or not content:
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(content)
            log.info("Wrote: %s (%d chars)", path, len(content))


# ─────────────────────────────────────────────────────────────
# CLI — python3 scripts/llm_runner.py coder
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Usage: python3 scripts/llm_runner.py <agent>")
        print("       e.g. python3 scripts/llm_runner.py coder")
        sys.exit(1)

    # Load env
    env = Path(".env")
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())

    agent  = sys.argv[1]
    state  = load_state()
    if not state:
        print("❌ No agent-state.json — run auto_orchestrator.py first")
        sys.exit(1)

    runner = AgentRunner()
    result = runner.run_agent(agent, state)

    print(f"\n{'✅' if result.success else '❌'} @{agent} — {result.provider}/{result.model}")
    if result.success:
        print(json.dumps(result.parsed, indent=2)[:1000])
        runner.apply_result(result, state)
    else:
        print(f"Error: {result.raw[:400]}")
        sys.exit(1)
