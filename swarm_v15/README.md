# SDLC Agent Swarm v7 — Autonomous Software Factory

> **v7 adds:** Auto-orchestrator · Tester agent · Deploy agent · Memory system · Observability · RAG context · Pluggable state (JSON/Redis/Postgres) · Dependency scanning · Cost tracking

---

## Quick Start

```bash
# 1. Setup tokens (interactive, validates live)
bash scripts/setup-tokens.sh

# 2a. Manual mode — Copilot Chat (Agent Mode)
code .
# Then: @orchestrator PROJ-123

# 2b. Auto mode — full pipeline, no manual steps
python3 scripts/auto_orchestrator.py PROJ-123
python3 scripts/auto_orchestrator.py PROJ-123 --dry-run        # simulate
python3 scripts/auto_orchestrator.py PROJ-123 --skip-architect  # bugs/tasks
```

---

## Pipeline

```
@orchestrator PROJ-123
    │
    ├── story/feature ──► @architect ──┐
    │   (design + Confluence)          │
    └── bug/task/refactor ─────────────┤
                                       ▼
                                   @coder
                              (RAG + memory aware
                               clean code enforced)
                                       │
                                       ▼
                                   @tester
                              (generate + run + coverage)
                                       │
                                       ▼
                                   @critic
                              (security + SCA + lint)
                                       │
                                  blocking?
                               ┌───────┴───────┐
                           @coder (fix)    @reviewer
                                           (validate ACs)
                               └───────┬───────┘
                                   approved?
                                       │
                                       ▼
                                   @github (PR)
                                       │
                               human review + merge
                                       │
                                       ▼
                                   @deploy
                              (staging + smoke tests)
```

---

## Agents

| Agent | Model | New in v7 |
|---|---|---|
| `@orchestrator` | Claude Sonnet | Routes to auto-orchestrator flow |
| `@architect` | Claude Opus | Seeds agent memory with decisions |
| `@coder` | Claude Sonnet | RAG context + memory injection |
| **`@tester`** ⭐ | Claude Sonnet | **New** — dedicated test generation + coverage |
| `@critic` | GPT-4o | + Dependency vuln scan (SCA) |
| `@reviewer` | Claude Opus | AC coverage table per criterion |
| `@github` | Claude Sonnet | Idempotent PR creation |
| **`@deploy`** ⭐ | Claude Sonnet | **New** — staging deploy + smoke tests + rollback |

---

## File Structure

```
.vscode/
  settings.json                 ← 8 agent definitions
  agents/
    orchestrator-agent.md
    architect-agent.md
    coder-agent.md
    tester-agent.md             ← NEW
    critic-agent.md
    reviewer-agent.md
    github-agent.md
    deploy-agent.md             ← NEW

.github/
  copilot-instructions.md       ← Global rules, clean code standards

scripts/
  setup-tokens.sh               ← Interactive setup + live token validation
  lib.sh                        ← Shared bash helpers
  agent_lib.py                  ← Shared Python helpers (v7: +security, +validation)
  state_manager.py              ← NEW — JSON/Redis/Postgres backends
  memory.py                     ← NEW — cross-ticket learning
  observability.py              ← NEW — cost and runtime metrics
  rag.py                        ← NEW — code + doc context injection
  auto_orchestrator.py          ← NEW — fully autonomous pipeline runner

memory/                         ← Persistent agent memory (gitignored)
observability/                  ← Metrics files (gitignored)
state/                          ← Per-ticket states if MULTI_TICKET=1 (gitignored)
```

---

## State Backend

```bash
STATE_BACKEND=json       # default — agent-state.json
STATE_BACKEND=redis      # pip install redis + REDIS_URL=redis://...
STATE_BACKEND=postgres   # pip install psycopg2-binary + DATABASE_URL=postgresql://...
MULTI_TICKET=1           # one file per ticket in state/
```

---

## Observability

```bash
python3 scripts/observability.py    # aggregate metrics across all runs
python3 scripts/memory.py           # memory summary + known pitfalls
python3 scripts/state_manager.py    # list pipeline states
python3 scripts/rag.py              # preview RAG context for current ticket
```

---

## Improvements Implemented (from agent_swarm_improvements.md)

| # | Improvement | Status |
|---|---|---|
| 1 | Orchestrator — auto sequencing + retry + failure handling | ✅ `auto_orchestrator.py` |
| 2 | Jira integration | ✅ All agents (was v6) |
| 3 | Git integration — auto branch + commit + PR | ✅ `@coder` + `@github` (was v6) |
| 4 | Tester agent | ✅ `tester-agent.md` |
| 5 | Security — secrets + SCA + input validation | ✅ `agent_lib.scan_secrets()`, `dependency_scan()`, `validate_input()` |
| 6 | Observability — success/failure + cost + runtime | ✅ `observability.py` |
| 7 | Memory — past decisions + mistakes | ✅ `memory.py` |
| 8 | RAG — codebase + doc context | ✅ `rag.py` |
| 9 | Feedback loop — auto retry after reviewer | ✅ `auto_orchestrator.py` loop |
| 10 | State — pluggable JSON/Redis/Postgres | ✅ `state_manager.py` |
| 11 | CI/CD — runs on PR creation | ✅ GitHub Actions triggered by `@github` |
| 12 | Human-in-the-loop — approval before merge | ✅ PR requires human review |
| 13 | Extensible agents | ✅ Add new `.md` + entry in `settings.json` |
| 14 | Cost optimisation — cheaper models first | ✅ Sonnet for coder/github, Opus only for architect/reviewer |
| 15 | Deploy agent — staging + smoke tests | ✅ `deploy-agent.md` |

---

## Roadmap

### Phase 1 (v7 — done)
Orchestrator · Jira · Git · Tester · Security · Observability · Memory · RAG · State · CI/CD · Human loop · Deploy

### Phase 2
- Performance agent (load testing before PR)
- Multi-repo support
- Slack/Teams notifications
- Dashboard web UI (`python3 -m http.server` on `observability/`)

### Phase 3
- Vector DB for RAG (Pinecone / pgvector)
- Fine-tuned models on your codebase
- Automated regression detection
