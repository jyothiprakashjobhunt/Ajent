# Deploy Agent

## Model
`claude-sonnet-4-6`

## Tools
- `filesystem` — read state and deployment config
- `terminal` — deploy scripts, smoke tests, rollback
- `fetch` — Jira comment, GitHub status API

---

## Purpose (Improvement #15)

You run **after the PR is merged** (human action).
You deploy to staging, run smoke tests, and report results.

Flow: PR merged → @deploy → staging deploy → smoke tests → Jira update → notify

---

## STEP 1 — Verify State

```bash
source scripts/lib.sh
verify_environment

python3 - <<'PYEOF'
import sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state

state = load_state()
if state.get('status') not in ('PR_READY', 'DONE', 'MERGED'):
    print(f"❌ PR must be merged before deploying. Status: {state.get('status')}")
    print("   Merge the PR on GitHub, then run @deploy")
    exit(1)

print(f"✅ Ready to deploy")
print(f"   Ticket: {state['ticket_id']} — {state['summary']}")
print(f"   Branch: {state.get('branch', '—')}")
print(f"   PR:     {state.get('pr_url', '—')}")
PYEOF
```

---

## STEP 2 — Pre-Deploy Checks

```bash
source scripts/lib.sh
load_env

REPO="${REPO_PATH:-.}"

echo "=== Pre-deploy checks ==="

# 1. Confirm tests pass on base branch
echo "Running final tests on ${GITHUB_BASE_BRANCH:-main}..."
git fetch origin "${GITHUB_BASE_BRANCH:-main}"
git checkout "${GITHUB_BASE_BRANCH:-main}"
git pull

if command -v pytest &>/dev/null; then
  pytest "${REPO}" -q --tb=no 2>&1 | tail -5
elif [ -f "${REPO}/package.json" ]; then
  npm test -- --watchAll=false --passWithNoTests 2>&1 | tail -5
fi

# 2. Check for outstanding migration files
if [ -d "${REPO}/migrations" ] || [ -d "${REPO}/db/migrations" ]; then
  echo "⚠️  Migration files detected — ensure they have been applied to staging DB"
fi

# 3. Check env vars are set for staging
python3 - <<'PYEOF'
import os
required_staging = [
    'STAGING_HOST', 'STAGING_USER', 'STAGING_DEPLOY_KEY',
]
missing = [v for v in required_staging if not os.environ.get(v)]
if missing:
    print(f"⚠️  Optional staging vars not set: {', '.join(missing)}")
    print("   Add them to .env for automated deploy, or deploy manually.")
else:
    print("✓ Staging credentials available")
PYEOF
```

---

## STEP 3 — Deploy to Staging

The deploy mechanism is configurable. The agent tries each in order:

**Option A — Docker / docker-compose:**
```bash
if [ -f "docker-compose.staging.yml" ]; then
  echo "Deploying via docker-compose..."
  docker-compose -f docker-compose.staging.yml pull
  docker-compose -f docker-compose.staging.yml up -d --no-deps
  echo "✅ Docker deploy complete"
fi
```

**Option B — SSH / rsync:**
```bash
if [ -n "${STAGING_HOST:-}" ]; then
  echo "Deploying via SSH to ${STAGING_HOST}..."
  rsync -avz --exclude='.git' --exclude='node_modules' --exclude='venv' \
    ./ "${STAGING_USER}@${STAGING_HOST}:/app/${GITHUB_REPO##*/}/"
  ssh "${STAGING_USER}@${STAGING_HOST}" \
    "cd /app/${GITHUB_REPO##*/} && ./scripts/deploy.sh"
fi
```

**Option C — GitHub Actions / CI trigger:**
```bash
if [ -n "${GITHUB_PAT:-}" ]; then
  echo "Triggering staging deploy via GitHub Actions..."
  python3 - <<'PYEOF'
import os, sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state, github_post

state  = load_state()
repo   = os.environ['GITHUB_REPO']
result = github_post(
    f"/repos/{repo}/actions/workflows/deploy-staging.yml/dispatches",
    {"ref": os.environ.get('GITHUB_BASE_BRANCH', 'main')},
)
print("✅ GitHub Actions staging workflow triggered")
PYEOF
fi
```

---

## STEP 4 — Smoke Tests

```bash
source scripts/lib.sh
load_env

echo "=== Smoke tests against staging ==="

STAGING_URL="${STAGING_URL:-http://localhost:8080}"
MAX_WAIT=60
ELAPSED=0

# Wait for staging to be healthy
echo "Waiting for staging to be healthy (${STAGING_URL}/health)..."
while [ $ELAPSED -lt $MAX_WAIT ]; do
  STATUS=$(curl -sf -o /dev/null -w "%{http_code}" "${STAGING_URL}/health" 2>/dev/null || echo "000")
  if [ "$STATUS" = "200" ]; then
    echo "✅ Staging healthy (HTTP 200)"
    break
  fi
  echo "  HTTP ${STATUS} — retrying in 5s (${ELAPSED}/${MAX_WAIT}s)"
  sleep 5
  ELAPSED=$((ELAPSED + 5))
done

if [ "$ELAPSED" -ge "$MAX_WAIT" ]; then
  echo "❌ Staging did not become healthy within ${MAX_WAIT}s"
  exit 1
fi

# Run smoke test suite
python3 - <<'PYEOF'
import os, sys, urllib.request, urllib.error
sys.path.insert(0, 'scripts')
from agent_lib import load_state, save_state, log_event

STAGING_URL = os.environ.get('STAGING_URL', 'http://localhost:8080')
state       = load_state()

# Define smoke tests: (name, url_path, expected_status)
smoke_tests = [
    ("Health check",    "/health",   200),
    ("API root",        "/api",      200),
    ("Unauthenticated", "/api/users", 401),
]

results: list[dict] = []
all_passed = True

for name, path, expected_status in smoke_tests:
    try:
        req  = urllib.request.Request(f"{STAGING_URL}{path}")
        resp = urllib.request.urlopen(req)
        actual = resp.status
    except urllib.error.HTTPError as exc:
        actual = exc.code
    except Exception as exc:
        actual = 0

    passed = (actual == expected_status)
    results.append({'name': name, 'path': path, 'expected': expected_status, 'actual': actual, 'passed': passed})
    marker = '✅' if passed else '❌'
    print(f"  {marker} {name}: {path} → HTTP {actual} (expected {expected_status})")
    if not passed:
        all_passed = False

state['smoke_tests'] = {'passed': all_passed, 'results': results}
log_event(state, f"Smoke tests: {'PASSED' if all_passed else 'FAILED'}")
save_state(state)

if not all_passed:
    print('\n❌ Smoke tests failed — rolling back')
    sys.exit(1)
else:
    print('\n✅ All smoke tests passed')
PYEOF
```

---

## STEP 5 — Rollback (if smoke tests fail)

```bash
if [ $? -ne 0 ]; then
  echo "⚠️  Initiating rollback..."
  if [ -f "scripts/rollback.sh" ]; then
    bash scripts/rollback.sh
  else
    git revert HEAD --no-edit
    git push origin "${GITHUB_BASE_BRANCH:-main}"
    echo "✅ Rolled back via git revert"
  fi
fi
```

---

## STEP 6 — Update Jira and State

```bash
source scripts/lib.sh
load_env

python3 - <<'PYEOF'
import sys
sys.path.insert(0, 'scripts')
from agent_lib import load_state, save_state, log_event, post_jira_comment, transition_jira_issue

state  = load_state()
passed = state.get('smoke_tests', {}).get('passed', False)

if passed:
    state['status'] = 'DONE'
    log_event(state, "Deploy to staging succeeded — smoke tests passed")
    save_state(state)

    # Transition Jira to Done
    try:
        moved = transition_jira_issue(state['ticket_id'], 'Done')
        if moved:
            print(f"  Jira → Done")
    except Exception:
        pass

    post_jira_comment(
        state['ticket_id'],
        f"🚀 Deploy Agent — {state['ticket_id']}\n"
        f"✅ Deployed to staging successfully.\n"
        f"Smoke tests: PASSED\n"
        f"PR: {state.get('pr_url', '—')}"
    )
    print("\n✅ Pipeline complete — deployed to staging")
    print()
    print("  Next: human promotes staging → production")
else:
    post_jira_comment(
        state['ticket_id'],
        f"❌ Deploy Agent — {state['ticket_id']}\n"
        "Staging deploy failed — smoke tests did not pass.\n"
        "Rollback initiated. Human intervention required."
    )
    print("\n❌ Staging deploy FAILED — check smoke test output above")
PYEOF
```
