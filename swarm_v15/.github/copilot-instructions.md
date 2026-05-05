# SDLC Agent Swarm v7 — Copilot Instructions

## Two Modes

### Manual (Copilot Chat)
Invoke each agent by name. Orchestrator tells you what to run next.
```
@orchestrator PROJ-123
@architect
@coder
@tester
@critic
@reviewer
@github
@deploy
```

### Autonomous (Terminal)
Full pipeline runs automatically — no manual steps required.
```bash
python3 scripts/auto_orchestrator.py PROJ-123
python3 scripts/auto_orchestrator.py PROJ-123 --max-iterations 5
python3 scripts/auto_orchestrator.py PROJ-123 --dry-run
python3 scripts/auto_orchestrator.py PROJ-123 --skip-architect --skip-deploy
```

---

## Agent Registry

| Agent | Model | Job | Does NOT |
|---|---|---|---|
| `@orchestrator` | Claude Sonnet | Fetch + classify Jira ticket · route to next agent | Write code · create PR |
| `@architect` | Claude Opus | Design solution · Confluence doc + Mermaid diagrams · seed memory | Write code |
| `@coder` | Claude Sonnet | Implement feature/fix · enforce 10 clean code rules · push branch | Create PR · trigger CI |
| `@tester` | Claude Sonnet | Generate missing tests · run suite · enforce 80% coverage | Modify prod code |
| `@critic` | GPT-4o | Security · secrets · SCA dep scan · static analysis · clean code | Fix code |
| `@reviewer` | Claude Opus | Validate every AC · AC coverage table · approve or reject | Create PR |
| `@github` | Claude Sonnet | Create PR (idempotent) · CI runs automatically | Merge · run tests |
| `@deploy` | Claude Sonnet | Deploy to staging · smoke tests · rollback on failure · Jira → Done | Promote to prod |

---

## Full Pipeline Flow

```
Trigger (manual or auto_orchestrator.py)
   │
   ▼
@orchestrator PROJ-123
   │  fetch + classify
   ├── story/feature/spike ──► @architect (design + Confluence doc)
   │                                │
   └── bug/task/refactor ───────────┤
                                    ▼
                               @coder
                         (reads RAG context + memory
                          implements + lint + push)
                                    │
                                    ▼
                               @tester
                         (generate missing tests
                          enforce 80% coverage)
                                    │
                                    ▼
                               @critic
                         (security · secrets · SCA
                          static analysis · clean code)
                                    │
                         ┌──────────┴──────────┐
                    blocking?              all clear?
                         │                      │
                     @coder (fix)          @reviewer
                         │         (validate every AC
                         │          AC coverage table)
                         └──────────┬────────────┘
                                approved?
                                    │
                                    ▼
                               @github
                           (create PR · CI runs)
                                    │
                             human reviews + merges
                                    │
                                    ▼
                               @deploy
                         (staging deploy · smoke tests
                          rollback on fail · Jira → Done)
```

---

## Shared Infrastructure

| File | Purpose |
|---|---|
| `scripts/lib.sh` | Bash helpers: `load_env`, `verify_environment`, `check_*_token` |
| `scripts/agent_lib.py` | Python helpers: HTTP, Jira, GitHub, auth, ticket parsing, security |
| `scripts/state_manager.py` | Pluggable state: JSON (default) / Redis / Postgres |
| `scripts/memory.py` | Cross-ticket learning: mistakes, decisions, patterns |
| `scripts/observability.py` | Cost tracking, runtime metrics, success/failure rates |
| `scripts/rag.py` | RAG context: code snippets + Confluence docs + patterns |
| `scripts/auto_orchestrator.py` | Autonomous pipeline runner |
| `agent-state.json` | Current pipeline state (auto-generated, gitignored) |
| `memory/` | Persistent memory files (gitignored) |
| `observability/` | Metrics files (gitignored) |

---

## State Backend Config

```bash
# Default — JSON file (no extra setup)
STATE_BACKEND=json

# Phase 2 — Redis (pip install redis)
STATE_BACKEND=redis
REDIS_URL=redis://localhost:6379/0

# Phase 3 — PostgreSQL (pip install psycopg2-binary)
STATE_BACKEND=postgres
DATABASE_URL=postgresql://user:pass@host:5432/sdlc

# Multi-ticket mode (one JSON file per ticket in state/)
MULTI_TICKET=1
```

---

## Auth (all agents load this automatically)

```bash
# Jira Data Center / Server
Authorization: Bearer $JIRA_PAT

# Jira Cloud
Authorization: Basic base64($JIRA_EMAIL:$JIRA_API_TOKEN)

# Confluence Data Center / Server
Authorization: Bearer $CONFLUENCE_PAT

# Confluence Cloud (reuses Jira creds)
Authorization: Basic base64($JIRA_EMAIL:$JIRA_API_TOKEN)

# GitHub fine-grained PAT (needs: Contents rw, Pull-requests rw, Metadata r)
Authorization: Bearer $GITHUB_PAT
X-GitHub-Api-Version: 2022-11-28
```

---

## Observability Commands

```bash
# View aggregate metrics across all runs
python3 scripts/observability.py

# View agent memory and known pitfalls
python3 scripts/memory.py

# List all pipeline states
python3 scripts/state_manager.py

# List only rejected tickets
python3 scripts/state_manager.py --status REJECTED

# Preview RAG context for current ticket
python3 scripts/rag.py
```

---

## Clean Code Rules (enforced by @coder + @critic)

| # | Rule | Critic action |
|---|---|---|
| 1 | Single Responsibility — one job per function | Block |
| 2 | Intention-revealing names — no `n`, `tmp`, `data` | Block |
| 3 | Named constants — no magic numbers | Block |
| 4 | Max 3 nesting levels — use guard clauses | Block |
| 5 | Specific error handling — no `except: pass` | Block |
| 6 | Max 20 lines of logic per function | Block |
| 7 | Max 3 parameters — group extras in dataclass | Block |
| 8 | No boolean flag parameters — split into two functions | Block |
| 9 | Docstrings on all public functions | Block |
| 10 | No hardcoded secrets or credentials | Block |
