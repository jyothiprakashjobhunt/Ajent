# Integration Layer

## Overview

This document describes how each agent connects to external systems.
All integrations use PAT tokens loaded from `.env`.

---

## Jira Integration

Used by: `@orchestrator`, `@coder`, `@reviewer`, `@github`

```
Jira DC/Server:  Authorization: Bearer $JIRA_PAT
Jira Cloud:      Authorization: Basic base64($JIRA_EMAIL:$JIRA_API_TOKEN)
```

### Endpoints Used

| Operation | Method | Endpoint |
|---|---|---|
| Fetch ticket | GET | `/rest/api/3/issue/{ticket_id}` |
| Add comment | POST | `/rest/api/3/issue/{ticket_id}/comment` |
| Get transitions | GET | `/rest/api/3/issue/{ticket_id}/transitions` |
| Transition status | POST | `/rest/api/3/issue/{ticket_id}/transitions` |

### Comment Format (Atlassian Document Format)
```python
def make_jira_comment(text: str) -> dict:
    return {
        "body": {
            "type": "doc", "version": 1,
            "content": [
                {"type": "paragraph",
                 "content": [{"type": "text", "text": line}]}
                for line in text.split('\n') if line
            ]
        }
    }
```

---

## Confluence Integration

Used by: `@architect`

```
Confluence DC/Server:  Authorization: Bearer $CONFLUENCE_PAT
Confluence Cloud:      Authorization: Basic base64($CONFLUENCE_EMAIL:$CONFLUENCE_API_TOKEN)
```

### Endpoints Used

| Operation | Method | Endpoint |
|---|---|---|
| Create page | POST | `/rest/api/content` |
| Update page | PUT | `/rest/api/content/{page_id}` |
| Get page | GET | `/rest/api/content/{page_id}` |

### Page Creation Payload
```python
{
    "type":  "page",
    "title": f"[DESIGN] [{ticket_id}] {summary}",
    "space": {"key": CONFLUENCE_SPACE_KEY},
    "ancestors": [{"id": CONFLUENCE_PARENT_PAGE_ID}],  # optional
    "body": {
        "storage": {
            "value":          html_content,
            "representation": "storage"
        }
    }
}
```

### Mermaid Diagrams in Confluence
```html
<ac:structured-macro ac:name="mermaid">
  <ac:plain-text-body><![CDATA[
flowchart TD
    A --> B
  ]]></ac:plain-text-body>
</ac:structured-macro>
```

---

## GitHub Integration

Used by: `@coder` (push branch), `@github` (create PR)

```
Authorization: Bearer $GITHUB_PAT
Accept: application/vnd.github+json
```

### Endpoints Used

| Operation | Agent | Method | Endpoint |
|---|---|---|---|
| Check open PRs | @github | GET | `/repos/{repo}/pulls?head={branch}&state=open` |
| Create PR | @github | POST | `/repos/{repo}/pulls` |
| Get PR files | @critic | GET | `/repos/{repo}/pulls/{pr}/files` |
| Post PR review | @critic | POST | `/repos/{repo}/pulls/{pr}/reviews` |

### Git Push (PAT in remote URL)
```bash
git remote set-url origin "https://${GITHUB_PAT}@github.com/${GITHUB_REPO}.git"
git push -f origin "$BRANCH"
```

---

## CI/CD Integration

**Triggered automatically** when `@github` creates the PR.
No agent calls CI directly.

```
GitHub Actions:  .github/workflows/*.yml runs on pull_request event
Jenkins:         Webhook from GitHub fires on PR creation
Other:           Any CI connected to GitHub webhooks
```

### What CI Should Run
```yaml
# .github/workflows/ci.yml (example)
on:
  pull_request:
    branches: [main]

jobs:
  test:
    steps:
      - run: pytest tests/ -v
      - run: bandit -r src/
      - run: flake8 src/
```

CI passes or fails — agents have no further role.
Human reviews CI results and merges the PR.

---

## State File — `agent-state.json`

The integration bus between all agents.

```json
{
  "run_id":               "abc12345",
  "ticket_id":            "PROJ-123",
  "ticket_type":          "story",
  "status":               "APPROVED",
  "summary":              "Add rate limiting to login endpoint",
  "description":          "...",
  "acceptance_criteria":  ["Lock after 5 attempts", "Return 429"],
  "priority":             "High",
  "issue_type":           "Story",
  "jira_url":             "https://jira.co/browse/PROJ-123",
  "design_doc_url":       "https://confluence.co/wiki/...",
  "branch":               "feature/proj-123-rate-limiting",
  "commit_sha":           "abc1234...",
  "pr_url":               "",
  "pr_number":            0,
  "test_result":          {"passed": true, "output": "..."},
  "critic_passed":        true,
  "critic_feedback":      [],
  "reviewer_feedback":    [],
  "iteration":            0,
  "pipeline_log": [
    {"time": "2025-01-01T10:00:00", "event": "Orchestrator analysed PROJ-123 — type: story"},
    {"time": "2025-01-01T10:05:00", "event": "Design doc written: https://confluence..."},
    {"time": "2025-01-01T10:30:00", "event": "Branch pushed: feature/proj-123... @ abc1234"},
    {"time": "2025-01-01T10:35:00", "event": "Critic: PASSED"},
    {"time": "2025-01-01T10:40:00", "event": "Reviewer: APPROVED"}
  ]
}
```
