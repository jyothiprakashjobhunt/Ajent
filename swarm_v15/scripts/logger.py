#!/usr/bin/env python3
"""
logger.py — Structured logging for the SDLC agent pipeline (Update #6)

Provides:
  - Console output with colour and emoji level indicators
  - JSON-structured file logs in logs/pipeline.jsonl (one event per line)
  - Per-agent named loggers
  - Never logs secrets (scrubs known patterns)

Usage:
    from logger import get_logger
    log = get_logger("coder")
    log.info("Branch pushed: %s", branch_name)
    log.error("Test failed: %s", error)
    log.warning("Coverage below threshold: %d%%", pct)
"""

from __future__ import annotations

import json
import logging
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ─────────────────────────────────────────────────────────────
# Config
# ─────────────────────────────────────────────────────────────

LOG_DIR   = Path("logs")
LOG_FILE  = LOG_DIR / "pipeline.jsonl"
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()

# Colour codes for console output
_COLOURS = {
    "DEBUG":    "\033[36m",    # cyan
    "INFO":     "\033[32m",    # green
    "WARNING":  "\033[33m",    # yellow
    "ERROR":    "\033[31m",    # red
    "CRITICAL": "\033[35m",    # magenta
    "RESET":    "\033[0m",
}
_EMOJI = {
    "DEBUG":    "🔍",
    "INFO":     "ℹ️ ",
    "WARNING":  "⚠️ ",
    "ERROR":    "❌",
    "CRITICAL": "🚨",
}

# Secret patterns to scrub from log messages (never log raw tokens)
_SECRET_PATTERNS = [
    re.compile(r"(ghp_)[a-zA-Z0-9]{36}"),
    re.compile(r"(github_pat_)[a-zA-Z0-9_]{82}"),
    re.compile(r"(glpat-)[a-zA-Z0-9_\-]{20,}"),
    re.compile(r"(sk-ant-api\d+-)[a-zA-Z0-9\-_]{40,}"),
    re.compile(r"(sk-)[a-zA-Z0-9]{48}"),
    re.compile(r"(AKIA)[0-9A-Z]{16}"),
]


def _scrub(message: str) -> str:
    """Replace secret token values with [REDACTED] in log messages."""
    for pattern in _SECRET_PATTERNS:
        message = pattern.sub(r"\1[REDACTED]", message)
    return message


# ─────────────────────────────────────────────────────────────
# Handlers
# ─────────────────────────────────────────────────────────────

class _ColourConsoleHandler(logging.StreamHandler):
    """Console handler with colour, emoji, and secret scrubbing."""

    def format(self, record: logging.LogRecord) -> str:
        level   = record.levelname
        colour  = _COLOURS.get(level, "")
        reset   = _COLOURS["RESET"]
        emoji   = _EMOJI.get(level, "  ")
        ts      = datetime.now(timezone.utc).strftime("%H:%M:%S")
        name    = record.name.ljust(14)
        message = _scrub(record.getMessage())

        if record.exc_info:
            message += "\n" + self.formatException(record.exc_info)

        return f"{colour}{emoji} {ts}  {name}  {message}{reset}"


class _JsonlFileHandler(logging.FileHandler):
    """
    Writes one JSON object per line to logs/pipeline.jsonl.
    Format: {"time": "...", "level": "INFO", "agent": "coder", "message": "..."}
    """

    def emit(self, record: logging.LogRecord) -> None:
        entry: dict[str, Any] = {
            "time":    datetime.now(timezone.utc).isoformat(),
            "level":   record.levelname,
            "agent":   record.name,
            "message": _scrub(record.getMessage()),
        }
        if record.exc_info:
            entry["exception"] = self.formatException(record.exc_info)

        # Extra fields attached via log.info("msg", extra={...})
        for key in ("ticket_id", "agent_name", "status", "pr_url", "branch"):
            if hasattr(record, key):
                entry[key] = getattr(record, key)

        try:
            self.stream.write(json.dumps(entry) + "\n")
            self.flush()
        except Exception:
            self.handleError(record)


# ─────────────────────────────────────────────────────────────
# Factory
# ─────────────────────────────────────────────────────────────

_configured_loggers: set[str] = set()


def get_logger(name: str) -> logging.Logger:
    """
    Return a named logger configured with console + JSONL file output.

    Args:
        name: Short name for this logger, e.g. 'coder', 'git_client'.

    Returns:
        Configured logging.Logger instance.
    """
    logger = logging.getLogger(name)

    if name in _configured_loggers:
        return logger

    logger.setLevel(getattr(logging, LOG_LEVEL, logging.INFO))
    logger.propagate = False

    # Console handler
    console = _ColourConsoleHandler(sys.stdout)
    console.setLevel(logging.DEBUG)
    logger.addHandler(console)

    # File handler (JSONL)
    LOG_DIR.mkdir(exist_ok=True)
    try:
        file_handler = _JsonlFileHandler(str(LOG_FILE), mode="a", encoding="utf-8")
        file_handler.setLevel(logging.DEBUG)
        logger.addHandler(file_handler)
    except OSError as exc:
        logger.warning("Could not open log file %s: %s", LOG_FILE, exc)

    _configured_loggers.add(name)
    return logger


# ─────────────────────────────────────────────────────────────
# Pipeline event helpers
# ─────────────────────────────────────────────────────────────

def log_agent_start(agent: str, ticket_id: str) -> None:
    """Log the start of an agent run with ticket context."""
    log = get_logger(agent)
    log.info("▶ Starting @%s for %s", agent, ticket_id)


def log_agent_success(agent: str, ticket_id: str, detail: str = "") -> None:
    """Log a successful agent completion."""
    log = get_logger(agent)
    msg = f"✅ @{agent} completed for {ticket_id}"
    if detail:
        msg += f" — {detail}"
    log.info(msg)


def log_agent_failure(agent: str, ticket_id: str, reason: str) -> None:
    """Log an agent failure with reason."""
    log = get_logger(agent)
    log.error("❌ @%s failed for %s: %s", agent, ticket_id, reason)


def log_pr_created(pr_url: str, ticket_id: str) -> None:
    """Log PR creation."""
    log = get_logger("github")
    log.info("🔀 PR created for %s: %s", ticket_id, pr_url)


def log_deploy_result(success: bool, ticket_id: str, env: str = "staging") -> None:
    """Log deployment result."""
    log = get_logger("deploy")
    if success:
        log.info("🚀 Deploy to %s succeeded for %s", env, ticket_id)
    else:
        log.error("💥 Deploy to %s FAILED for %s", env, ticket_id)


# ─────────────────────────────────────────────────────────────
# Log reader CLI — python3 scripts/logger.py [--tail N] [--level ERROR]
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Read pipeline log")
    parser.add_argument("--tail",  type=int, default=50,    help="Show last N entries")
    parser.add_argument("--level", type=str, default="",    help="Filter by level e.g. ERROR")
    parser.add_argument("--agent", type=str, default="",    help="Filter by agent name")
    args = parser.parse_args()

    if not LOG_FILE.exists():
        print("No log file yet — run the pipeline first")
        sys.exit(0)

    lines = LOG_FILE.read_text().strip().splitlines()

    entries: list[dict] = []
    for line in lines:
        try:
            e = json.loads(line)
            if args.level and e.get("level") != args.level.upper():
                continue
            if args.agent and e.get("agent") != args.agent:
                continue
            entries.append(e)
        except json.JSONDecodeError:
            pass

    for entry in entries[-args.tail:]:
        level  = entry.get("level", "INFO")
        colour = _COLOURS.get(level, "")
        reset  = _COLOURS["RESET"]
        emoji  = _EMOJI.get(level, "  ")
        ts     = entry.get("time", "")[:19].replace("T", " ")
        agent  = entry.get("agent", "").ljust(14)
        msg    = entry.get("message", "")
        print(f"{colour}{emoji} {ts}  {agent}  {msg}{reset}")

    print(f"\n({len(entries)} entries shown from {LOG_FILE})")
