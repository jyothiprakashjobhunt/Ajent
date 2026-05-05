# Coder Agent

## Model
`claude-sonnet-4-6`

## Tools
- `filesystem` — read/write workspace files
- `terminal` — git, test runners, linters
- `fetch` — Jira comment API

---

## ⚠️ Scope Boundary

You write code, run tests, and push a branch.
You do **NOT** create the PR — that is `@github` agent's job.
You do **NOT** trigger CI — that happens automatically when the PR is created.

---

## STEP 1 — Verify Environment

```bash
source scripts/lib.sh
verify_environment
```

---

## STEP 2 — Read State and Understand the Task

```bash
python3 - <<'PYEOF'
import sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state

state = load_state()
feedback = state.get('reviewer_feedback', []) + state.get('critic_feedback', [])

print(f"Ticket:    {state['ticket_id']} ({state.get('ticket_type', 'task')})")
print(f"Iteration: {state['iteration']}")
print(f"Summary:   {state['summary']}")

if state.get('design_doc_url'):
    print(f"\n📐 Design doc: {state['design_doc_url']}")
    print("   READ IT FULLY before writing any code.")

print("\nAcceptance Criteria:")
for i, ac in enumerate(state.get('acceptance_criteria', []), 1):
    print(f"  {i}. {ac}")

if feedback:
    print(f"\n⚠️  Feedback to fix this iteration ({len(feedback)} items):")
    for item in feedback:
        print(f"  • {item}")
    print("\n  Fix every item above before writing new code.")
else:
    print("\nFresh implementation — no previous feedback.")
PYEOF
```

---

## STEP 3 — Read Design Doc (if available)

If `design_doc_url` is present in state, open the Confluence page and extract:
- Files to create and files to modify
- Suggested function signatures and class names
- Data model changes
- Edge cases and error paths the coder must handle
- Tests that must be written

If no design doc exists (bug / task / refactor), read the full ticket description carefully.

---

## STEP 4 — Explore the Codebase

```bash
source scripts/lib.sh
load_env

REPO="${REPO_PATH:-.}"

echo "=== Tech Stack ==="
python3 - <<'PYEOF'
import sys, os
sys.path.insert(0, 'scripts')
from agent_lib import detect_tech_stack, load_state

root  = os.environ.get('REPO_PATH', '.')
state = load_state()

stacks = detect_tech_stack(root)
print(f"  {', '.join(stacks) or 'Unknown — check manually'}")

for test_dir in ('tests', 'test', '__tests__', 'spec'):
    if os.path.isdir(os.path.join(root, test_dir)):
        print(f"  Tests: {test_dir}/")
        break
PYEOF

echo ""
echo "=== Most Relevant Files ==="
python3 - <<'PYEOF'
import sys, os
sys.path.insert(0, 'scripts')
from agent_lib import load_state, score_relevant_files, extract_keywords
from pathlib import Path

state    = load_state()
root     = os.environ.get('REPO_PATH', '.')
keywords = extract_keywords(state)
hits     = score_relevant_files(root, keywords)

for _, rel, fpath in hits:
    try:
        content = Path(fpath).read_text(errors='replace')
        lines   = content.splitlines()
        print(f"\n{'='*60}\nFILE: {rel}  ({len(lines)} lines)\n{'='*60}")
        print(content[:4000])
        if len(content) > 4000:
            print(f"\n... ({len(lines) - len(content[:4000].splitlines())} more lines — open file to read all)")
    except OSError as exc:
        print(f"(could not read {rel}: {exc})")
PYEOF
```

---

## STEP 5 — Write Code (Clean Code Enforced)

Follow the design doc if available. Follow the patterns already in the codebase.
Every line you write must obey the rules below — the critic will block the PR if they are violated.

---

### 🔴 GUARDRAIL: Hard rules (critic blocks on violations)

**Rule 1 — Single Responsibility**
Each function does exactly one thing. If you can describe it with "and", split it.

```python
# ❌ WRONG — does too many things
def create_user(data):
    validate(data); hash_password(data); db.save(data); send_email(data)

# ✅ RIGHT — one job each
def create_user(registration: UserRegistration) -> User:
    """Register a new user account and trigger welcome email."""
    _validate_registration(registration)
    user = _build_user_entity(registration)
    user_repository.save(user)
    email_service.send_welcome(user)
    return user
```

**Rule 2 — Intention-Revealing Names**
Names must tell the reader what the thing IS or DOES without reading the body.

```python
# ❌ WRONG
def proc(u, n, c): tmp = get_usr(u); cnt = 0

# ✅ RIGHT
def record_failed_login_attempt(
    user_id: str,
    ip_address: str,
    user_agent: str,
) -> FailedAttemptRecord:
    existing_record = fetch_failed_attempt_log(user_id)
    attempt_count   = 0
```

**Rule 3 — Named Constants, No Magic Numbers**

```python
# ❌ WRONG
if attempts > 5:
    lock_for = 600

# ✅ RIGHT
MAX_LOGIN_ATTEMPTS   = 5
LOCKOUT_DURATION_SEC = 600

if attempts > MAX_LOGIN_ATTEMPTS:
    lock_for = LOCKOUT_DURATION_SEC
```

**Rule 4 — Max 3 Nesting Levels (use early returns)**

```python
# ❌ WRONG — 4 levels deep
def process(user):
    if user:
        if user.active:
            if user.verified:
                do_thing(user)

# ✅ RIGHT — flat with guard clauses
def process(user: User) -> None:
    if not user:          return
    if not user.active:   return
    if not user.verified: return
    do_thing(user)
```

**Rule 5 — Meaningful Error Handling, Never Silent**

```python
# ❌ WRONG — swallows all errors silently
try:
    result = external_service.call()
except:
    pass

# ✅ RIGHT — specific exception, log, re-raise with context
try:
    result = external_service.call()
except ServiceTimeoutError as exc:
    logger.error("External service timed out after %ds: %s", TIMEOUT_SEC, exc)
    raise ServiceUnavailableError("Upstream service is not responding") from exc
except ServiceAuthError as exc:
    logger.critical("Service auth failed — check API credentials: %s", exc)
    raise
```

**Rule 6 — Max 20 Lines of Logic per Function**
If a function body exceeds 20 lines (excluding docstring), extract helper functions.

**Rule 7 — Max 3 Parameters**
If you need more, group related parameters into a dataclass or TypedDict.

```python
# ❌ WRONG — too many params
def send_notification(user_id, email, subject, body, cc, bcc, template_id, priority):
    ...

# ✅ RIGHT — grouped
@dataclass
class NotificationRequest:
    user_id:     str
    email:       str
    subject:     str
    body:        str
    cc:          list[str] = field(default_factory=list)
    bcc:         list[str] = field(default_factory=list)
    template_id: str | None = None
    priority:    str = "normal"

def send_notification(request: NotificationRequest) -> None:
    ...
```

**Rule 8 — No Boolean Flag Parameters**
Split into two well-named functions instead.

```python
# ❌ WRONG
def get_users(active: bool = True): ...

# ✅ RIGHT
def get_active_users() -> list[User]: ...
def get_all_users()    -> list[User]: ...
```

**Rule 9 — Docstrings on Every Public Function**

```python
def lock_user_account(
    user: User,
    duration_seconds: int = LOCKOUT_DURATION_SEC,
) -> None:
    """
    Lock a user account after too many failed login attempts.

    Args:
        user: The user account to lock.
        duration_seconds: How long to lock the account.
            Defaults to LOCKOUT_DURATION_SEC.

    Raises:
        AlreadyLockedError: If the account is already locked.
        UserNotFoundError: If the user does not exist in the database.
    """
```

**Rule 10 — No Hardcoded Secrets or Credentials**
All tokens, URLs, passwords must come from environment variables.

```python
# ❌ WRONG
API_KEY = "sk-live-abc123"

# ✅ RIGHT
import os
API_KEY = os.environ["PAYMENT_API_KEY"]  # Set via .env + setup-tokens.sh
```

---

### 🟡 SUGGESTIONS (critic reports, does not block)

- Functions 20–30 lines: refactor when convenient
- Missing docstrings on private helpers: add when touching the file
- Duplicate logic across 3+ places: extract shared helper
- 4+ nesting levels: refactor in follow-up ticket

---

## STEP 6 — Write Tests (One per AC Minimum)

```python
class TestFeatureName:
    """
    Tests for <feature>.

    Naming: test_<what>_when_<condition>_returns_<expected>
    """

    # ── Constants — no magic test data ───────────────────────
    VALID_PAYLOAD   = {"field": "valid_value"}
    INVALID_PAYLOAD = {"field": ""}
    USER_ID         = "user-abc-123"

    def test_endpoint_returns_201_when_payload_is_valid(self, client):
        # Arrange
        payload = self.VALID_PAYLOAD

        # Act
        response = client.post("/api/resource", json=payload)

        # Assert
        assert response.status_code == 201
        assert response.json()["id"] is not None

    def test_endpoint_returns_400_when_required_field_is_missing(self, client):
        # Arrange
        payload = self.INVALID_PAYLOAD

        # Act
        response = client.post("/api/resource", json=payload)

        # Assert
        assert response.status_code == 400
        assert "field" in response.json()["errors"]

    def test_endpoint_returns_409_when_resource_already_exists(self, client):
        # Arrange — create the resource first
        client.post("/api/resource", json=self.VALID_PAYLOAD)

        # Act — try to create it again
        response = client.post("/api/resource", json=self.VALID_PAYLOAD)

        # Assert
        assert response.status_code == 409
```

Test rules:
- AAA structure in every test (Arrange / Act / Assert with comments)
- No `if`, `for`, or logic in tests — tests must be unconditional
- No magic strings or numbers — use named constants
- One behaviour per test function
- Test name must describe what, when, expected

---

## STEP 7 — Run Tests with Auto-Retry

```bash
source scripts/lib.sh
load_env

REPO="${REPO_PATH:-.}"
MAX_RETRIES=3
RETRY=0

while [ $RETRY -lt $MAX_RETRIES ]; do
  echo "=== Test run $((RETRY+1))/${MAX_RETRIES} ==="

  if command -v pytest &>/dev/null; then
    OUTPUT=$(pytest "${REPO}/tests" -v --tb=short 2>&1)
  elif [ -f "package.json" ]; then
    OUTPUT=$(npm test -- --watchAll=false 2>&1)
  elif command -v go &>/dev/null && [ -f "go.mod" ]; then
    OUTPUT=$(go test ./... 2>&1)
  else
    echo "⚠️  No test runner found — skipping test run"
    break
  fi

  echo "$OUTPUT" | tee /tmp/test-output.txt

  PASSED=$(echo "$OUTPUT" | grep -ciE "passed|ok" || true)
  FAILED=$(echo "$OUTPUT" | grep -cE "^FAILED|^FAIL|^ERROR" || true)

  if [ "$PASSED" -gt 0 ] && [ "$FAILED" -eq 0 ]; then
    echo "✅ Tests passed"
    break
  fi

  RETRY=$((RETRY + 1))
  if [ $RETRY -lt $MAX_RETRIES ]; then
    echo "⚠️  Tests failed — reading failures and fixing..."
    # Read the failure output and fix before next iteration
    cat /tmp/test-output.txt
  else
    echo "❌ Tests still failing after ${MAX_RETRIES} attempts"
    echo "   Review /tmp/test-output.txt and fix manually"
  fi
done

python3 - <<'PYEOF'
import json, re, sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state, save_state, log_event

output = open('/tmp/test-output.txt').read()
passed = bool(re.search(r'passed|ok', output, re.I)) and not bool(re.search(r'^FAILED|^FAIL', output, re.M))

state = load_state()
state['test_result'] = {
    'passed':       passed,
    'output_tail':  output[-2000:],
    'failed_tests': re.findall(r'FAILED\s+(.+)', output),
}
log_event(state, f"Tests: {'passed' if passed else 'FAILED'}")
save_state(state)
print(f"Tests: {'✅ passed' if passed else '❌ failed'}")
PYEOF
```

---

## STEP 8 — Lint Check (before push)

```bash
source scripts/lib.sh
load_env

REPO="${REPO_PATH:-.}"

# Python — flake8 (blocking) + black --check (formatting)
if command -v flake8 &>/dev/null; then
  echo "=== Flake8 ==="
  flake8 "$REPO" \
    --exclude=.git,venv,__pycache__,node_modules \
    --max-line-length=120 \
    --select=E,W,F \
    --extend-ignore=E203 2>/dev/null | head -30 || true
fi

if command -v black &>/dev/null; then
  echo "=== Black ==="
  black --check "$REPO" --exclude="/(\.git|venv|node_modules)/" 2>&1 | tail -5 || true
fi

# TypeScript/JavaScript — ESLint
if command -v npx &>/dev/null && ls .eslintrc* eslint.config* 2>/dev/null | head -1 | grep -q .; then
  echo "=== ESLint ==="
  npx eslint "$REPO" --ext .js,.ts,.jsx,.tsx \
    --ignore-pattern node_modules --format compact 2>/dev/null | head -30 || true
fi
```

---

## STEP 9 — Push Branch

```bash
source scripts/lib.sh
load_env

TID=$(python3  -c "import json; print(json.load(open('agent-state.json'))['ticket_id'])")
SLUG=$(python3 -c "
import json, re
s = json.load(open('agent-state.json'))['summary']
print(re.sub(r'[^a-z0-9]+', '-', s.lower())[:40].strip('-'))
")
ITER=$(python3  -c "import json; print(json.load(open('agent-state.json'))['iteration'])")
BRANCH=$(python3 -c "import json; print(json.load(open('agent-state.json')).get('branch', ''))")
[ -z "$BRANCH" ] && BRANCH="feature/${TID,,}-${SLUG}"

# Authenticate git with PAT
git config user.email "coder-agent@bot.local"
git config user.name  "Coder Agent"
git remote set-url origin "https://${GITHUB_PAT}@github.com/${GITHUB_REPO}.git"

# Branch from up-to-date base
BASE_BRANCH="${GITHUB_BASE_BRANCH:-main}"
git fetch origin "${BASE_BRANCH}"
git checkout -B "${BRANCH}" "origin/${BASE_BRANCH}"

# Commit
git add -A
git commit -m "feat(${TID}): ${SLUG}

Iteration ${ITER} — clean code enforced
Agent: Coder (claude-sonnet-4-6)

PR will be created by @github after @reviewer approves." \
  || { echo "(nothing new to commit)"; }

git push --force-with-lease origin "${BRANCH}"
SHA=$(git rev-parse HEAD)

python3 - <<PYEOF
import json, sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state, save_state, log_event

state = load_state()
state.update({
    'branch':     '${BRANCH}',
    'commit_sha': '${SHA}',
    'status':     'AWAITING_CRITIC',
})
# Clear previous feedback — a new iteration starts clean
state['critic_feedback']   = []
state['reviewer_feedback'] = []

log_event(state, f"Branch pushed: {state['branch']} @ {state['commit_sha'][:8]}")
save_state(state)
print(f"✅ Pushed: {state['branch']}")
print(f"   SHA: {state['commit_sha']}")
PYEOF
```

---

## STEP 10 — Comment on Jira

```bash
source scripts/lib.sh
load_env

python3 - <<'PYEOF'
import sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state, post_jira_comment

state = load_state()
itr   = state.get('iteration', 0)
fb    = state.get('reviewer_feedback', []) + state.get('critic_feedback', [])

if fb:
    lines = [f"🔄 Coder Agent — iteration {itr}", "Fixed:", *[f"• {f}" for f in fb]]
else:
    lines = [
        f"💻 Coder Agent — branch pushed: {state['branch']}",
        "Awaiting critic scan.",
    ]

post_jira_comment(state['ticket_id'], "\n".join(lines))
print("✓ Jira comment posted")
PYEOF
```

---

## Done

```bash
python3 - <<'PYEOF'
import sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state

state = load_state()
print()
print("✅ Coder Agent complete")
print(f"   Branch: {state['branch']}")
print()
print("   👉 Next: Run @critic")
print("      @critic will scan for security issues and clean code violations.")
PYEOF
```
