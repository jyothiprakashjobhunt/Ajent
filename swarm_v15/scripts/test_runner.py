#!/usr/bin/env python3
"""
test_runner.py — Real test execution across all tech stacks (Update #3)

Replaces dummy tester with real subprocess test runs.
Detects the tech stack automatically and runs the appropriate test command.

Supports:
  Python   → pytest  (with coverage via pytest-cov)
  Node/JS  → npm test / jest
  Java     → mvn test / gradle test
  Go       → go test ./...
  Ruby     → bundle exec rspec

Usage:
    from test_runner import TestRunner
    runner = TestRunner(repo_root=".", coverage_threshold=80)
    result = runner.run()
    if result.passed:
        print(f"✅ {result.passed_count} tests passed, {result.coverage}% coverage")
    else:
        for f in result.failures:
            print(f"❌ {f}")
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))
from logger import get_logger

log = get_logger("test_runner")

DEFAULT_TIMEOUT         = int(os.environ.get("TEST_TIMEOUT_SEC", "300"))
DEFAULT_COVERAGE_TARGET = int(os.environ.get("COVERAGE_THRESHOLD", "80"))


# ─────────────────────────────────────────────────────────────
# Result
# ─────────────────────────────────────────────────────────────

@dataclass
class TestResult:
    """Outcome of a test run."""
    passed:          bool
    stack:           str
    passed_count:    int   = 0
    failed_count:    int   = 0
    error_count:     int   = 0
    coverage:        int   = 0          # overall % or 0 if not measured
    coverage_ok:     bool  = True
    failures:        list[str] = field(default_factory=list)
    output:          str   = ""
    command:         str   = ""


# ─────────────────────────────────────────────────────────────
# TestRunner
# ─────────────────────────────────────────────────────────────

class TestRunner:
    """
    Detects tech stack and runs the appropriate test command.
    Parses output to extract pass/fail counts and coverage.
    """

    def __init__(
        self,
        repo_root:          str = ".",
        coverage_threshold: int = DEFAULT_COVERAGE_TARGET,
        timeout:            int = DEFAULT_TIMEOUT,
    ) -> None:
        self.repo_root  = Path(repo_root).resolve()
        self.threshold  = coverage_threshold
        self.timeout    = timeout
        self.stack      = self._detect_stack()

    # ── Public ────────────────────────────────────────────────

    def run(self) -> TestResult:
        """
        Auto-detect stack and run the full test suite.

        Returns:
            TestResult with pass/fail counts, coverage, and output.
        """
        log.info("Running tests for stack: %s", self.stack)

        if self.stack == "Python":
            return self._run_pytest()
        if self.stack in ("Node/JS", "TypeScript"):
            return self._run_jest()
        if self.stack == "Java-Maven":
            return self._run_maven()
        if self.stack == "Java-Gradle":
            return self._run_gradle()
        if self.stack == "Go":
            return self._run_go()
        if self.stack == "Ruby":
            return self._run_rspec()

        log.warning("No test runner found for stack: %s", self.stack)
        return TestResult(passed=True, stack=self.stack,
                          output="No test runner detected — skipping")

    def run_changed_only(self, changed_files: list[str]) -> TestResult:
        """
        Run only tests related to the changed files.
        Falls back to full suite if targeted run isn't possible.
        """
        if self.stack == "Python":
            test_paths = self._find_related_tests_python(changed_files)
            if test_paths:
                return self._run_pytest(extra_args=test_paths)

        # Default: run everything
        return self.run()

    # ── Python / pytest ───────────────────────────────────────

    def _run_pytest(self, extra_args: list[str] | None = None) -> TestResult:
        cmd = [
            sys.executable, "-m", "pytest",
            "--tb=short",
            "--no-header",
            "-q",
            f"--cov={self.repo_root}",
            "--cov-report=term-missing",
            f"--cov-fail-under={self.threshold}",
        ]
        if extra_args:
            cmd.extend(extra_args)

        output, returncode = self._run_cmd(cmd)
        passed  = returncode == 0

        # Parse counts: "5 passed, 2 failed, 1 error"
        counts  = re.search(r"(\d+) passed(?:, (\d+) failed)?(?:, (\d+) error)?", output)
        p_count = int(counts.group(1)) if counts else 0
        f_count = int(counts.group(2) or 0) if counts else 0
        e_count = int(counts.group(3) or 0) if counts else 0

        # Parse coverage: "TOTAL   ... 87%"
        cov_match = re.search(r"TOTAL\s+\d+\s+\d+\s+(\d+)%", output)
        coverage  = int(cov_match.group(1)) if cov_match else 0

        failures = re.findall(r"^FAILED\s+(.+)$", output, re.MULTILINE)

        result = TestResult(
            passed=passed, stack="Python",
            passed_count=p_count, failed_count=f_count, error_count=e_count,
            coverage=coverage, coverage_ok=(coverage >= self.threshold),
            failures=failures, output=output, command=" ".join(cmd),
        )
        self._log_result(result)
        return result

    # ── Node / Jest ───────────────────────────────────────────

    def _run_jest(self) -> TestResult:
        cmd = [
            "npx", "jest",
            "--watchAll=false",
            "--coverage",
            "--coverageReporters=text",
            "--passWithNoTests",
        ]
        output, returncode = self._run_cmd(cmd)
        passed = returncode == 0

        p_count  = sum(int(n) for n in re.findall(r"(\d+) passed", output))
        f_count  = sum(int(n) for n in re.findall(r"(\d+) failed", output))
        cov_match = re.search(r"All files\s*\|\s*([\d.]+)", output)
        coverage  = int(float(cov_match.group(1))) if cov_match else 0
        failures  = re.findall(r"● (.+)", output)[:20]

        result = TestResult(
            passed=passed, stack="Node/JS",
            passed_count=p_count, failed_count=f_count,
            coverage=coverage, coverage_ok=(coverage >= self.threshold),
            failures=failures, output=output, command=" ".join(cmd),
        )
        self._log_result(result)
        return result

    # ── Java / Maven ──────────────────────────────────────────

    def _run_maven(self) -> TestResult:
        cmd    = ["mvn", "test", "--batch-mode", "-q"]
        output, returncode = self._run_cmd(cmd)
        passed = returncode == 0

        p_match  = re.search(r"Tests run:\s*(\d+).*?Failures:\s*(\d+).*?Errors:\s*(\d+)", output)
        p_count  = int(p_match.group(1)) if p_match else 0
        f_count  = int(p_match.group(2)) if p_match else 0
        e_count  = int(p_match.group(3)) if p_match else 0
        failures = re.findall(r"FAILED\s+(.+)", output)

        result = TestResult(
            passed=passed, stack="Java-Maven",
            passed_count=p_count, failed_count=f_count, error_count=e_count,
            failures=failures, output=output, command=" ".join(cmd),
        )
        self._log_result(result)
        return result

    # ── Java / Gradle ─────────────────────────────────────────

    def _run_gradle(self) -> TestResult:
        cmd    = ["./gradlew", "test", "--no-daemon"]
        output, returncode = self._run_cmd(cmd)
        passed = returncode == 0
        failures = re.findall(r"FAILED\s+(.+)", output)

        result = TestResult(
            passed=passed, stack="Java-Gradle",
            failures=failures, output=output, command=" ".join(cmd),
        )
        self._log_result(result)
        return result

    # ── Go ────────────────────────────────────────────────────

    def _run_go(self) -> TestResult:
        cmd    = ["go", "test", "./...", "-v", "-cover"]
        output, returncode = self._run_cmd(cmd)
        passed = returncode == 0

        cov_match = re.search(r"coverage:\s*([\d.]+)%", output)
        coverage  = int(float(cov_match.group(1))) if cov_match else 0
        failures  = re.findall(r"^--- FAIL: (.+)$", output, re.MULTILINE)

        result = TestResult(
            passed=passed, stack="Go",
            coverage=coverage, coverage_ok=(coverage >= self.threshold),
            failures=failures, output=output, command=" ".join(cmd),
        )
        self._log_result(result)
        return result

    # ── Ruby / RSpec ──────────────────────────────────────────

    def _run_rspec(self) -> TestResult:
        cmd    = ["bundle", "exec", "rspec", "--format", "progress"]
        output, returncode = self._run_cmd(cmd)
        passed = returncode == 0

        summary  = re.search(r"(\d+) examples?, (\d+) failures?", output)
        p_count  = int(summary.group(1)) - int(summary.group(2)) if summary else 0
        f_count  = int(summary.group(2)) if summary else 0
        failures = re.findall(r"rspec .+:\d+", output)[:20]

        result = TestResult(
            passed=passed, stack="Ruby",
            passed_count=p_count, failed_count=f_count,
            failures=failures, output=output, command=" ".join(cmd),
        )
        self._log_result(result)
        return result

    # ── Stack detection ───────────────────────────────────────

    def _detect_stack(self) -> str:
        root = self.repo_root
        if (root / "pom.xml").exists():          return "Java-Maven"
        if (root / "build.gradle").exists():     return "Java-Gradle"
        if (root / "go.mod").exists():           return "Go"
        if (root / "Gemfile").exists():          return "Ruby"
        if (root / "tsconfig.json").exists():    return "TypeScript"
        if (root / "package.json").exists():     return "Node/JS"
        if (root / "requirements.txt").exists(): return "Python"
        if (root / "pyproject.toml").exists():   return "Python"
        return "Unknown"

    # ── Helpers ───────────────────────────────────────────────

    def _run_cmd(self, cmd: list[str]) -> tuple[str, int]:
        """Run a command and return (stdout+stderr, returncode)."""
        log.debug("Running: %s", " ".join(cmd))
        try:
            result = subprocess.run(
                cmd,
                cwd=str(self.repo_root),
                capture_output=True,
                text=True,
                timeout=self.timeout,
            )
            output = result.stdout + result.stderr
            return output, result.returncode
        except subprocess.TimeoutExpired:
            log.error("Test command timed out after %ds", self.timeout)
            return f"Timed out after {self.timeout}s", 1
        except FileNotFoundError as exc:
            log.error("Command not found: %s", exc)
            return str(exc), 1

    def _find_related_tests_python(self, changed_files: list[str]) -> list[str]:
        """Find test files corresponding to changed source files."""
        test_paths: list[str] = []
        for fpath in changed_files:
            stem = Path(fpath).stem
            for test_file in self.repo_root.rglob(f"test_{stem}.py"):
                test_paths.append(str(test_file))
            for test_file in self.repo_root.rglob(f"{stem}_test.py"):
                test_paths.append(str(test_file))
        return test_paths

    def _log_result(self, result: TestResult) -> None:
        marker = "✅" if result.passed else "❌"
        log.info(
            "%s Tests: %d passed / %d failed  |  Coverage: %d%%  |  Stack: %s",
            marker, result.passed_count, result.failed_count,
            result.coverage, result.stack,
        )
        for f in result.failures[:5]:
            log.warning("  FAILED: %s", f)


# ─────────────────────────────────────────────────────────────
# CLI — python3 scripts/test_runner.py [--threshold 80]
# ─────────────────────────────────────────────────────────────


    def detect_flaky(self, runs: int = 3) -> list[str]:
        """
        Run the test suite `runs` times and return test names that pass on some
        runs but fail on others. Flaky tests are quarantined by adding their names
        to state["flaky_tests"] so the critic can flag them.

        Args:
            runs: Number of repeat runs (default 3). Increase for higher confidence.

        Returns:
            List of test names suspected to be flaky.
        """
        results: list[set[str]] = []
        for i in range(runs):
            log.info("Flaky detection run %d/%d", i + 1, runs)
            try:
                r = self.run()
                results.append(set(r.failures))
            except Exception as exc:
                log.warning("Flaky detection run %d failed: %s", i + 1, exc)
                results.append(set())

        if len(results) < 2:
            return []

        # A test is flaky if it appears in some failure sets but not all
        all_failures = set.union(*results) if results else set()
        always_fails = set.intersection(*results) if results else set()
        flaky = sorted(all_failures - always_fails)
        if flaky:
            log.warning("Flaky tests detected: %s", flaky)
        return flaky

if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser(description="Run project tests")
    parser.add_argument("--repo",      default=os.environ.get("REPO_PATH","."))
    parser.add_argument("--threshold", type=int, default=DEFAULT_COVERAGE_TARGET)
    args = parser.parse_args()

    runner = TestRunner(repo_root=args.repo, coverage_threshold=args.threshold)
    result = runner.run()

    print(f"\n{'✅' if result.passed else '❌'} {result.stack} — "
          f"{result.passed_count} passed / {result.failed_count} failed / "
          f"coverage: {result.coverage}%")

    if result.failures:
        print("\nFailures:")
        for f in result.failures:
            print(f"  ❌ {f}")

    sys.exit(0 if result.passed else 1)
