# Critic Agent

## Model
`gpt-4o` — independent model family for unbiased scanning

## Tools
- `filesystem` — read all changed files
- `terminal` — run static analysis tools

---

## ⚠️ Scope Boundary

You SCAN and REPORT only.
You do **NOT** fix code.
Blocking issues → set state to REJECTED → user runs `@coder` to fix.

---

## STEP 1 — Read State

```bash
source scripts/lib.sh
verify_environment

python3 - <<'PYEOF'
import sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state

state = load_state()
print(f"Branch:    {state.get('branch', '(none)')}")
print(f"Ticket:    {state.get('ticket_id')} — {state.get('summary')}")
print(f"Iteration: {state.get('iteration', 0)}")
PYEOF
```

---

## STEP 2 — Get Changed Files

```bash
git diff "origin/${GITHUB_BASE_BRANCH:-main}...HEAD" --name-only > /tmp/critic-changed.txt
echo "=== Changed files ==="
cat /tmp/critic-changed.txt
echo ""
git diff "origin/${GITHUB_BASE_BRANCH:-main}...HEAD" > /tmp/critic-full-diff.txt
echo "(full diff written to /tmp/critic-full-diff.txt)"
```

---

## STEP 3 — Static Analysis

```bash
source scripts/lib.sh
load_env
REPO="${REPO_PATH:-.}"

# ── Python: security (bandit) ─────────────────────────────────
if command -v bandit &>/dev/null; then
  echo "--- Bandit (Python security) ---"
  bandit -r "$REPO" \
    --exclude "$REPO/.git,$REPO/venv,$REPO/node_modules,$REPO/__pycache__" \
    --severity-level medium \
    --format json \
    --output /tmp/bandit.json 2>/dev/null || true

  python3 - <<'PYEOF'
import json, os
try:
    results = json.load(open('/tmp/bandit.json')).get('results', [])
    if results:
        for r in results:
            print(f"  [{r['issue_severity']:8}] {r['filename']}:{r['line_number']} — {r['issue_text']}")
    else:
        print("  ✓ No bandit issues")
except FileNotFoundError:
    print("  (bandit output not found)")
PYEOF
fi

# ── Python: style and logic (flake8) ─────────────────────────
if command -v flake8 &>/dev/null; then
  echo "--- Flake8 (style/logic) ---"
  flake8 "$REPO" \
    --exclude=.git,venv,__pycache__,node_modules \
    --max-line-length=120 \
    --select=E,W,F \
    --output-file=/tmp/flake8.txt 2>/dev/null || true
  if [ -s /tmp/flake8.txt ]; then
    head -25 /tmp/flake8.txt
  else
    echo "  ✓ No flake8 issues"
  fi
fi

# ── TypeScript / JavaScript: ESLint ──────────────────────────
if command -v npx &>/dev/null && ls .eslintrc* eslint.config* 2>/dev/null | head -1 | grep -q .; then
  echo "--- ESLint ---"
  npx eslint "$REPO" --ext .js,.ts,.jsx,.tsx \
    --ignore-pattern node_modules \
    --format compact 2>/dev/null | head -25 || true
fi

# ── Secret scanner (all files) ───────────────────────────────
echo "--- Secret scan ---"
python3 - <<'PYEOF'
import re, os
from pathlib import Path

# Pattern: (regex, human-readable label)
PATTERNS = [
    (r"(?i)(api[_-]?key|apikey)\s*[:=]\s*[\"']?([a-zA-Z0-9_\-]{20,})",  "API Key"),
    (r"(?i)(password|passwd|secret)\s*[:=]\s*[\"']?(\S{8,})",            "Password/Secret"),
    (r"ghp_[a-zA-Z0-9]{36}",                                             "GitHub PAT (ghp_)"),
    (r"github_pat_[a-zA-Z0-9_]{82}",                                     "GitHub Fine-grained PAT"),
    (r"glpat-[a-zA-Z0-9_\-]{20,}",                                       "GitLab PAT"),
    (r"sk-ant-[a-zA-Z0-9\-_]{40,}",                                      "Anthropic Key"),
    (r"-----BEGIN (RSA|EC|OPENSSH) PRIVATE KEY-----",                     "Private Key"),
    (r"(?i)aws_access_key_id\s*[:=]\s*[A-Z0-9]{20}",                     "AWS Access Key"),
    (r"(?i)AKIA[0-9A-Z]{16}",                                             "AWS Access Key ID"),
]

# Files/dirs to skip — includes agent markdown files themselves
SKIP_PATHS = {
    '.git', 'venv', 'node_modules', '__pycache__', '.env', '.env.backup',
    'setup-tokens.sh', 'lib.sh', 'agent_lib.py',
    'coder-agent.md', 'critic-agent.md', 'reviewer-agent.md',
    'orchestrator-agent.md', 'github-agent.md', 'architect-agent.md',
}

root = os.environ.get('REPO_PATH', '.')
hits = []

for dirpath, dirnames, filenames in os.walk(root):
    dirnames[:] = [d for d in dirnames if d not in SKIP_PATHS]
    for fname in filenames:
        if fname in SKIP_PATHS:
            continue
        fpath = os.path.join(dirpath, fname)
        try:
            content = Path(fpath).read_text(errors='replace')
            for pattern, label in PATTERNS:
                for match in re.finditer(pattern, content):
                    line_no = content[:match.start()].count('\n') + 1
                    rel     = os.path.relpath(fpath, root)
                    hits.append(f"  [SECRET] {rel}:{line_no} — {label}")
        except OSError:
            pass

if hits:
    for h in hits[:30]:
        print(h)
    if len(hits) > 30:
        print(f"  ... and {len(hits)-30} more secrets found")
else:
    print("  ✓ No hardcoded secrets found")
PYEOF
```

---

## STEP 4 — Read All Changed Files in Full

```bash
python3 - <<'PYEOF'
from pathlib import Path

changed = Path('/tmp/critic-changed.txt').read_text().strip().split('\n')
for fpath in changed:
    if not fpath:
        continue
    p = Path(fpath)
    if p.exists():
        content = p.read_text(errors='replace')
        print(f"\n{'='*60}\nFILE: {fpath}  ({len(content.splitlines())} lines)\n{'='*60}")
        print(content)
    else:
        print(f"(deleted or not found in workspace): {fpath}")
PYEOF
```

Now evaluate each file against these criteria:

### 🔴 Blocking (will reject — run `@coder` to fix)

| Rule | What to check |
|------|---------------|
| **Injection risk** | SQL/shell/command built with string formatting instead of parameterised queries or subprocess lists |
| **Missing auth** | HTTP endpoints without authentication/authorisation checks |
| **Unvalidated input** | User-supplied data passed directly to filesystem paths, shell commands, or DB queries |
| **Silent exceptions** | `except: pass` or `except Exception: pass` that swallows errors without logging |
| **Function too long** | Any function body exceeding 30 lines of logic (not counting docstring) |
| **Hardcoded secrets** | Any token, password, API key, or URL with credentials in source code |
| **Worthless tests** | Test functions that have no real `assert` statements, or only assert `True` |
| **Magic numbers** | Numeric literals used directly in logic (not assigned to a named constant) |
| **Deep nesting** | 5+ nesting levels without guard-clause flattening |

### 🟡 Suggestions only (report but do not block)

- Functions 20–30 lines: suggest extracting helpers
- Missing docstrings on public functions
- Duplicate logic (DRY opportunity) across 3+ files
- 4 nesting levels: suggest early return refactor
- Missing type annotations on public functions

---

## STEP 5 — Write Report and Update State

Write your findings to `/tmp/critic-report.json` in this exact schema:

```json
{
  "comments": [
    {
      "severity": "blocking",
      "file": "src/auth/login.py",
      "line": 42,
      "rule": "silent-exception",
      "comment": "Line 42: except:pass swallows all errors — log and re-raise with context"
    },
    {
      "severity": "suggestion",
      "file": "src/utils/helpers.py",
      "line": 88,
      "rule": "missing-docstring",
      "comment": "Public function format_date() lacks a docstring"
    }
  ]
}
```

Then update state:

```bash
source scripts/lib.sh
load_env

python3 - <<'PYEOF'
import json, sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state, save_state, log_event

report   = json.load(open('/tmp/critic-report.json'))
blocking = [c for c in report.get('comments', []) if c.get('severity') == 'blocking']
approved = len(blocking) == 0

state = load_state()
state['critic_passed']  = approved
state['critic_feedback'] = [
    f"{c.get('file','?')}:{c.get('line','?')} — {c['comment']}"
    for c in blocking
]
state['status'] = 'AWAITING_REVIEW' if approved else 'REJECTED'

log_event(state, f"Critic: {'PASSED' if approved else f'FAILED ({len(blocking)} blocking)'}")
save_state(state)

if approved:
    print("\n✅ PASSED — no blocking issues")
    print("\n   👉 Next: Run @reviewer")
    print("      @reviewer will validate acceptance criteria coverage.")
else:
    print(f"\n❌ FAILED — {len(blocking)} blocking issue(s):")
    for c in blocking:
        print(f"   [{c.get('file','?')}:{c.get('line','?')}] {c['comment']}")
    print()
    print("   👉 Next: Run @coder")
    print("      @coder will read critic_feedback and fix every item.")

suggestions = [c for c in report.get('comments', []) if c.get('severity') == 'suggestion']
if suggestions:
    print(f"\n   💡 {len(suggestions)} suggestion(s) (non-blocking):")
    for s in suggestions:
        print(f"   [{s.get('file','?')}:{s.get('line','?')}] {s['comment']}")
PYEOF
```
