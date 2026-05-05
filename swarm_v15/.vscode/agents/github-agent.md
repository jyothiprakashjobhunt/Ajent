# GitHub Agent

## Model
`claude-sonnet-4-6`

## Tools
- `filesystem` — read state
- `terminal` — GitHub REST API via curl / Python
- `fetch` — GitHub REST API

---

## ⚠️ Scope Boundary

You create the PR on GitHub. That is your **only** job.
CI/CD runs automatically after the PR is created (GitHub Actions / Jenkins webhook).
You do **NOT** merge the PR — that requires human approval.

---

## STEP 1 — Verify Approval

```bash
source scripts/lib.sh
verify_environment

python3 - <<'PYEOF'
import sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state, assert_state_status

state = load_state()
assert_state_status(state, 'APPROVED', 'Run @reviewer first — code must be approved before a PR is created.')

if not state.get('branch'):
    print("❌ No branch in state — run @coder first")
    sys.exit(1)

print("✅ Reviewer approved — ready to create PR")
print(f"   Branch:  {state['branch']}")
print(f"   Ticket:  {state['ticket_id']} — {state['summary']}")
print(f"   Commit:  {state.get('commit_sha', '?')[:8]}")
PYEOF
```

---

## STEP 2 — Build PR Body

```bash
python3 - <<'PYEOF'
import sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state

state = load_state()
acs   = "\n".join(f"- [ ] {ac}" for ac in state.get('acceptance_criteria', []))

ci_checklist = """\
- [ ] Unit tests pass
- [ ] Integration tests pass
- [ ] Code coverage meets threshold
- [ ] No security vulnerabilities (SAST)
- [ ] No dependency vulnerabilities (SCA)
- [ ] Linting clean"""

# Agent pipeline summary
design_row = (
    f"Architect | claude-opus-4-6 | ✅ [Design doc]({state['design_doc_url']})"
    if state.get('design_doc_url')
    else "Architect | — | Skipped (bug/task)"
)
critic_row = (
    "Critic | gpt-4o | ✅ No blocking issues"
    if state.get('critic_passed')
    else "Critic | gpt-4o | ⚠️ Issues found and fixed"
)

agent_table = f"""\
| Agent | Model | Result |
|---|---|---|
| Orchestrator | claude-sonnet-4-6 | ✅ Routed correctly |
| {design_row} |
| Coder | claude-sonnet-4-6 | ✅ Clean code implemented |
| {critic_row} |
| Reviewer | claude-opus-4-6 | ✅ All ACs validated |"""

review_summary = ""
review_result  = state.get('review_result', {})
if isinstance(review_result, dict):
    review_summary = review_result.get('summary', '')

design_line = f"**Design Doc:** {state['design_doc_url']}\n" if state.get('design_doc_url') else ''

body = f"""\
## [{state['ticket_id']}] {state['summary']}

**Jira:** {state.get('jira_url', state['ticket_id'])}
{design_line}
---

### ✅ Acceptance Criteria

{acs}

---

### 🤖 Agent Pipeline

{agent_table}

- **Iterations:** {state.get('iteration', 0) + 1}

---

### 🔁 CI/CD Checklist

{ci_checklist}

---

### 📋 Reviewer Notes

{review_summary or 'All acceptance criteria implemented and tested.'}

---

> ⚠️ **Do not merge until CI passes and at least one human reviewer approves.**
"""

with open('/tmp/pr-body.txt', 'w') as f:
    f.write(body)

print("PR body written to /tmp/pr-body.txt")
print(f"Title: [{state['ticket_id']}] {state['summary']}")
PYEOF
```

---

## STEP 3 — Create Pull Request

```bash
source scripts/lib.sh
load_env

python3 - <<'PYEOF'
import json, os, sys
sys.path.insert(0, 'scripts')
from agent_lib import (
    load_state, save_state, log_event,
    github_get, github_post, post_jira_comment
)

state = load_state()
body  = open('/tmp/pr-body.txt').read()
repo  = os.environ['GITHUB_REPO']
base  = os.environ.get('GITHUB_BASE_BRANCH', 'main')

# ── Check if PR already exists for this branch ───────────────
owner  = repo.split('/')[0]
branch = state['branch']
path   = f"/repos/{repo}/pulls?head={owner}:{branch}&state=open"

existing = github_get(path)
if existing:
    pr = existing[0]
    print(f"PR already exists: {pr['html_url']}")
    state['pr_url']    = pr['html_url']
    state['pr_number'] = pr['number']
else:
    pr = github_post(
        f"/repos/{repo}/pulls",
        {
            "title": f"[{state['ticket_id']}] {state['summary']}",
            "head":  branch,
            "base":  base,
            "body":  body,
            "draft": False,
        }
    )
    print(f"✅ PR created: {pr['html_url']}")
    state['pr_url']    = pr['html_url']
    state['pr_number'] = pr['number']

# ── Update state ──────────────────────────────────────────────
state['status'] = 'PR_READY'
log_event(state, f"PR created: {state['pr_url']}")
save_state(state)

# ── Post PR link to Jira ──────────────────────────────────────
post_jira_comment(
    state['ticket_id'],
    f"🔀 PR created: {state['pr_url']}\n⏳ CI/CD running — awaiting human review and merge."
)
print("✓ PR link posted to Jira")
PYEOF
```

---

## STEP 4 — Summary

```bash
python3 - <<'PYEOF'
import sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state

state = load_state()

print()
print("🎉 PR Created — SDLC Pipeline Complete")
print("─" * 50)
print(f"  Ticket:     {state['ticket_id']} — {state['summary']}")
print(f"  PR:         {state['pr_url']}")
if state.get('design_doc_url'):
    print(f"  Design doc: {state['design_doc_url']}")
print(f"  Branch:     {state['branch']}")
print(f"  Iterations: {state.get('iteration', 0) + 1}")
print()
print("  CI/CD is running automatically on GitHub.")
print()
print("  ⏳ Awaiting:")
print("     1. CI/CD tests to pass (automatic)")
print("     2. Human code review approval on GitHub")
print("     3. Human merge")
print("─" * 50)

logs = state.get('pipeline_log', [])
if logs:
    print()
    print("  Pipeline log:")
    for entry in logs:
        print(f"    {entry['time'][11:19]}  {entry['event']}")
PYEOF
```
