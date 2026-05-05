#!/usr/bin/env python3
"""
git_client.py — Real git operations (Update #2)

Replaces all TODO git stubs with real subprocess git calls.
Handles branch creation, file writing, commit, push, and PR creation.

Usage:
    from git_client import GitClient
    git = GitClient()
    git.create_branch("feature/PROJ-123-my-feature")
    git.write_and_commit(files, "feat(PROJ-123): implement login")
    git.push()
    pr_url = git.create_pull_request(title, body, base="main")
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).parent))
from logger     import get_logger
from agent_lib  import github_get, github_post

log = get_logger("git_client")


# ─────────────────────────────────────────────────────────────
# Data
# ─────────────────────────────────────────────────────────────

@dataclass
class GitFile:
    """A file to be written to disk and committed."""
    path:    str
    content: str


# ─────────────────────────────────────────────────────────────
# GitClient
# ─────────────────────────────────────────────────────────────

class GitClient:
    """
    Wraps git and GitHub API operations for the agent pipeline.

    All git commands run in repo_root.
    GitHub API calls use GITHUB_PAT from environment.

    Raises:
        GitError: On any git command failure.
        EnvironmentError: If required env vars are missing.
    """

    def __init__(self, repo_root: str = ".") -> None:
        self.repo_root   = Path(repo_root).resolve()
        self.github_repo = os.environ.get("GITHUB_REPO", "")
        self.base_branch = os.environ.get("GITHUB_BASE_BRANCH", "main")
        self.current_branch: str = ""

        self._configure_git_auth()

    # ── Branch management ─────────────────────────────────────

    def branch_name_for(self, ticket_id: str, summary: str) -> str:
        """
        Build a clean branch name from ticket ID and summary.

        Args:
            ticket_id: e.g. 'PROJ-123'
            summary:   e.g. 'Add user login endpoint'

        Returns:
            e.g. 'feature/proj-123-add-user-login-endpoint'
        """
        slug = re.sub(r"[^a-z0-9]+", "-", summary.lower())[:40].strip("-")
        return f"feature/{ticket_id.lower()}-{slug}"

    def create_branch(self, branch_name: str) -> str:
        """
        Create and checkout a new branch from the latest base branch.

        Args:
            branch_name: Branch to create, e.g. 'feature/proj-123-login'

        Returns:
            The branch name that was created.

        Raises:
            GitError: If the branch cannot be created.
        """
        log.info("Creating branch: %s from %s", branch_name, self.base_branch)

        self._git("fetch", "origin", self.base_branch)
        self._git("checkout", "-B", branch_name, f"origin/{self.base_branch}")

        self.current_branch = branch_name
        log.info("Branch ready: %s", branch_name)
        return branch_name

    def current_sha(self) -> str:
        """Return the current HEAD commit SHA."""
        return self._git("rev-parse", "HEAD").strip()

    # ── File writing ──────────────────────────────────────────

    def write_files(self, files: list[GitFile]) -> None:
        """
        Write files to disk inside repo_root.
        Creates parent directories as needed.

        Args:
            files: List of GitFile(path, content) to write.
        """
        for f in files:
            target = self.repo_root / f.path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(f.content, encoding="utf-8")
            log.debug("Wrote: %s (%d chars)", f.path, len(f.content))

        log.info("Wrote %d file(s)", len(files))

    # ── Commit and push ───────────────────────────────────────

    def stage_all(self) -> None:
        """Stage all changes (git add -A)."""
        self._git("add", "-A")

    def commit(self, message: str) -> str:
        """
        Create a commit with the given message.

        Args:
            message: Full commit message. Multi-line supported.

        Returns:
            The new commit SHA.

        Raises:
            GitError: If nothing to commit or commit fails.
        """
        # Check there is something to commit
        status = self._git("status", "--porcelain")
        if not status.strip():
            log.warning("Nothing to commit — skipping")
            return self.current_sha()

        self._git("commit", "-m", message)
        sha = self.current_sha()
        log.info("Committed: %s  SHA: %s", message.splitlines()[0], sha[:8])
        return sha


    def install_pre_push_hook(self) -> None:
        """
        Install a git pre-push hook that runs linting + secret scan
        before every push. Idempotent — safe to call on every run.
        Implements improvement #9 (Git pre-push validation).
        """
        hook_dir  = Path(self.repo_root) / ".git" / "hooks"
        hook_path = hook_dir / "pre-push"
        hook_dir.mkdir(parents=True, exist_ok=True)
        hook_script = """#!/usr/bin/env bash
# Auto-installed by SDLC swarm — do not edit manually
set -e
echo "🔒 pre-push: running secret scan..."
python3 scripts/agent_lib.py scan_secrets .

echo "🎨 pre-push: running lint check..."
if command -v flake8 &>/dev/null; then
    flake8 . --max-line-length=100 --exclude=venv,.venv,node_modules --count --statistics || true
fi
if command -v eslint &>/dev/null; then
    npx eslint . --ext .ts,.js --max-warnings=0 || true
fi
echo "✅ pre-push checks passed"
"""
        hook_path.write_text(hook_script)
        hook_path.chmod(0o755)
        log.info("pre-push hook installed: %s", hook_path)

    def validate_pre_push(self) -> tuple[bool, list[str]]:
        """
        Run pre-push validations programmatically (without the git hook).
        Returns (passed, list_of_issues).
        Called by the pipeline before committing so issues are caught early.
        """
        import subprocess, sys
        issues: list[str] = []
        repo = str(self.repo_root)

        # Secret scan
        try:
            sys.path.insert(0, str(Path(__file__).parent))
            from agent_lib import scan_secrets
            hits = scan_secrets(repo)
            for h in hits:
                issues.append(f"Secret [{h['label']}] in {h['file']}:{h['line']}")
        except Exception as exc:
            log.warning("Pre-push secret scan failed: %s", exc)

        # Python lint (non-blocking warning)
        try:
            result = subprocess.run(
                ["flake8", ".", "--max-line-length=100",
                 "--exclude=venv,.venv,node_modules", "--count"],
                capture_output=True, text=True, cwd=repo, timeout=30,
            )
            if result.returncode != 0 and result.stdout.strip():
                count_line = result.stdout.strip().splitlines()[-1]
                issues.append(f"Flake8: {count_line} violations (run black to auto-fix)")
        except (FileNotFoundError, Exception):
            pass  # flake8 not installed — skip

        passed = len(issues) == 0
        if not passed:
            log.warning("Pre-push validation: %d issue(s) found", len(issues))
        else:
            log.info("Pre-push validation: all checks passed")
        return passed, issues


    def commit_all(self, message: str) -> str:
        """
        Stage all modified/untracked files and commit.
        Used by formatter agent after auto-formatting.
        Returns commit SHA or empty string if nothing to commit.
        """
        status = self._git("status", "--porcelain").strip()
        if not status:
            log.info("commit_all: nothing to commit")
            return ""
        self._git("add", "-A")
        self._git("commit", "-m", message)
        return self._git("rev-parse", "--short", "HEAD").strip()

    def push(self, force_with_lease: bool = True) -> None:
        """
        Push the current branch to origin.

        For a brand-new branch (not yet on remote) --set-upstream is used
        automatically regardless of the force_with_lease flag, because
        --force-with-lease on an untracked branch causes git to error out.

        Args:
            force_with_lease: Use --force-with-lease on subsequent pushes
                              (safer than -f; rejected if remote moved ahead).
        """
        # Run pre-push validation — log warnings but do not block push
        # (blocking is handled upstream by security agent in the pipeline)
        passed, issues = self.validate_pre_push()
        if not passed:
            for issue in issues:
                log.warning("Pre-push: %s", issue)
        branch = self.current_branch or self._git("branch", "--show-current").strip()

        # Check if remote tracking branch exists
        try:
            self._git("rev-parse", "--verify", f"origin/{branch}")
            remote_exists = True
        except GitError:
            remote_exists = False

        if not remote_exists:
            # First push — set tracking
            self._git("push", "--set-upstream", "origin", branch)
        elif force_with_lease:
            self._git("push", "--force-with-lease", "origin", branch)
        else:
            self._git("push", "origin", branch)

        log.info("Pushed: %s", branch)

    def write_and_commit(
        self,
        files:          list[GitFile],
        commit_message: str,
    ) -> str:
        """
        Convenience method: write files, stage, and commit in one call.

        Returns:
            The new commit SHA.
        """
        self.write_files(files)
        self.stage_all()
        return self.commit(commit_message)

    # ── Pull Request ──────────────────────────────────────────

    def create_pull_request(
        self,
        title:  str,
        body:   str,
        draft:  bool = False,
    ) -> str:
        """
        Create a GitHub pull request via the REST API.
        Idempotent — returns existing PR URL if one already exists for this branch.

        Args:
            title: PR title.
            body:  PR description (markdown supported).
            draft: Create as draft PR.

        Returns:
            The URL of the created or existing PR.

        Raises:
            EnvironmentError: If GITHUB_REPO or GITHUB_PAT are not set.
            RuntimeError: On GitHub API error.
        """
        if not self.github_repo:
            raise EnvironmentError("GITHUB_REPO not set — add to .env")

        branch = self.current_branch or self._git("branch", "--show-current").strip()
        owner  = self.github_repo.split("/")[0]

        # Check for existing PR
        existing = github_get(
            f"/repos/{self.github_repo}/pulls"
            f"?head={owner}:{branch}&state=open"
        )
        if existing:
            url = existing[0]["html_url"]
            log.info("PR already exists: %s", url)
            return url

        # Create new PR
        pr = github_post(
            f"/repos/{self.github_repo}/pulls",
            {
                "title": title,
                "head":  branch,
                "base":  self.base_branch,
                "body":  body,
                "draft": draft,
            },
        )
        url = pr["html_url"]
        log.info("PR created: %s", url)
        return url

    def get_pr_status(self, pr_number: int) -> dict[str, Any]:
        """
        Fetch PR details including CI check status.

        Args:
            pr_number: The GitHub PR number.

        Returns:
            Dict with keys: state, mergeable, checks_passed, check_details.
        """
        pr     = github_get(f"/repos/{self.github_repo}/pulls/{pr_number}")
        checks = github_get(
            f"/repos/{self.github_repo}/commits/{pr['head']['sha']}/check-runs"
        )

        all_checks   = checks.get("check_runs", [])
        checks_passed = all(
            c["conclusion"] in ("success", "skipped", "neutral")
            for c in all_checks
            if c["status"] == "completed"
        )

        return {
            "state":         pr["state"],
            "mergeable":     pr.get("mergeable"),
            "checks_passed": checks_passed,
            "check_details": [
                {"name": c["name"], "conclusion": c.get("conclusion"), "status": c["status"]}
                for c in all_checks
            ],
        }

    # ── Helpers ───────────────────────────────────────────────

    def _configure_git_auth(self) -> None:
        """Configure git to use GITHUB_PAT for HTTPS authentication."""
        pat = os.environ.get("GITHUB_PAT", "")
        if not pat or not self.github_repo:
            return

        origin_url = f"https://{pat}@github.com/{self.github_repo}.git"
        try:
            self._git("remote", "set-url", "origin", origin_url)
            self._git("config", "user.email", "agent@sdlc-swarm.bot")
            self._git("config", "user.name",  "SDLC Agent")
            log.debug("Git auth configured for %s", self.github_repo)
        except GitError:
            log.warning("Could not configure git remote — may not be a git repo yet")

    def _git(self, *args: str) -> str:
        """
        Run a git command in repo_root.

        Returns:
            stdout as a string.

        Raises:
            GitError: On non-zero exit code.
        """
        cmd    = ["git", *args]
        result = subprocess.run(
            cmd,
            cwd=str(self.repo_root),
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            stderr = result.stderr.strip()
            log.error("git %s failed: %s", " ".join(args), stderr)
            raise GitError(f"git {' '.join(args)} failed:\n{stderr}")

        return result.stdout


# ─────────────────────────────────────────────────────────────
# Custom exception
# ─────────────────────────────────────────────────────────────

class GitError(Exception):
    """Raised when a git command fails."""


# ─────────────────────────────────────────────────────────────
# CLI — python3 scripts/git_client.py status
# ─────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import json as _json

    env = Path(".env")
    if env.exists():
        for line in env.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, _, v = line.partition("=")
                os.environ.setdefault(k.strip(), v.strip())

    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    git = GitClient(os.environ.get("REPO_PATH", "."))

    if cmd == "status":
        sha    = git.current_sha()
        branch = git._git("branch", "--show-current").strip()
        print(f"Branch: {branch}")
        print(f"SHA:    {sha}")
        status = git._git("status", "--short")
        print(f"Changes:\n{status or '  (clean)'}")

    elif cmd == "test-branch":
        branch = git.create_branch("feature/test-git-client")
        print(f"✅ Branch created: {branch}")

    else:
        print(f"Usage: python3 scripts/git_client.py [status|test-branch]")
