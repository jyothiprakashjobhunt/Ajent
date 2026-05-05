#!/usr/bin/env bash
# =============================================================
# setup-tokens.sh — Interactive PAT/token setup for agent swarm
# Run once before using any agent:
#   bash scripts/setup-tokens.sh
# =============================================================

set -euo pipefail
source "$(dirname "$0")/lib.sh"

ENV_FILE=".env"

echo ""
echo -e "${BOLD}${CYAN}╔══════════════════════════════════════════╗${RESET}"
echo -e "${BOLD}${CYAN}║      SDLC Agent Swarm — Token Setup      ║${RESET}"
echo -e "${BOLD}${CYAN}╚══════════════════════════════════════════╝${RESET}"
echo ""

# ─────────────────────────────────────────────────────────────
# Input helpers
# ─────────────────────────────────────────────────────────────

prompt_secret() {
  local label="$1" var_name="$2" hint="$3"
  local value=""
  echo -e "${CYAN}${label}${RESET}"
  echo -e "${YELLOW}  ${hint}${RESET}"
  while [ -z "$value" ]; do
    read -rsp "  Enter token (input hidden): " value
    echo ""
    [ -z "$value" ] && echo -e "${RED}  ✗ Token cannot be empty.${RESET}"
  done
  echo -e "${GREEN}  ✓ Received${RESET}\n"
  printf -v "$var_name" '%s' "$value"
}

prompt_value() {
  local label="$1" var_name="$2" hint="$3" default="${4:-}"
  local value=""
  echo -e "${CYAN}${label}${RESET}"
  echo -e "${YELLOW}  ${hint}${RESET}"
  if [ -n "$default" ]; then
    read -rp "  Value [${default}]: " value
    value="${value:-$default}"
  else
    while [ -z "$value" ]; do
      read -rp "  Value: " value
      [ -z "$value" ] && echo -e "${RED}  ✗ Cannot be empty.${RESET}"
    done
  fi
  echo -e "${GREEN}  ✓ Set${RESET}\n"
  printf -v "$var_name" '%s' "$value"
}

prompt_choice() {
  local label="$1" var_name="$2"
  shift 2
  local options=("$@")
  local choice=""
  echo -e "${CYAN}${label}${RESET}"
  for i in "${!options[@]}"; do
    echo "  $((i+1)). ${options[$i]}"
  done
  while true; do
    read -rp "  Choose [1-${#options[@]}]: " choice
    if [[ "$choice" =~ ^[0-9]+$ ]] && [ "$choice" -ge 1 ] && [ "$choice" -le "${#options[@]}" ]; then
      printf -v "$var_name" '%s' "${options[$((choice-1))]}"
      echo -e "${GREEN}  ✓ Selected: ${options[$((choice-1))]}${RESET}\n"
      break
    fi
    echo -e "${RED}  ✗ Invalid choice.${RESET}"
  done
}

# ─────────────────────────────────────────────────────────────
# Existing .env check
# ─────────────────────────────────────────────────────────────

if [ -f "$ENV_FILE" ]; then
  echo -e "${YELLOW}⚠  .env already exists.${RESET}"
  read -rp "   Overwrite? [y/N]: " overwrite
  if [[ ! "$overwrite" =~ ^[Yy]$ ]]; then
    echo "Keeping existing .env. Exiting."
    exit 0
  fi
  cp "$ENV_FILE" "${ENV_FILE}.backup"
  echo -e "${GREEN}  Backup saved → .env.backup${RESET}\n"
fi

# ─────────────────────────────────────────────────────────────
# 1. Anthropic API Key
# ─────────────────────────────────────────────────────────────

echo -e "${BOLD}── 1. Anthropic API Key ──────────────────────${RESET}"
echo "   Get yours at: https://console.anthropic.com/settings/keys"
echo "   Starts with: sk-ant-api03-..."
echo ""
prompt_secret "Anthropic API Key" ANTHROPIC_API_KEY "Starts with sk-ant-..."

# Validate format
if [[ ! "$ANTHROPIC_API_KEY" =~ ^sk-ant- ]]; then
  echo -e "${YELLOW}  ⚠  Key doesn't start with 'sk-ant-' — double check it${RESET}\n"
fi

# ─────────────────────────────────────────────────────────────
# 2. Jira
# ─────────────────────────────────────────────────────────────

echo -e "${BOLD}── 2. Jira Configuration ─────────────────────${RESET}\n"
prompt_choice "Which Jira deployment?" JIRA_TYPE \
  "Data Center / Server (PAT)" \
  "Cloud — atlassian.net (API Token)"

JIRA_PAT=""
JIRA_EMAIL=""
JIRA_API_TOKEN=""

if [ "$JIRA_TYPE" = "Data Center / Server (PAT)" ]; then
  prompt_value "Jira Base URL" JIRA_BASE_URL \
    "e.g. https://jira.yourcompany.com"
  # Strip trailing slash
  JIRA_BASE_URL="${JIRA_BASE_URL%/}"

  echo "   Create a PAT at:"
  echo "   ${JIRA_BASE_URL}/secure/ViewProfile.jspa → Personal Access Tokens"
  echo "   Required permissions: Browse Projects, Create Issues, Add Comments"
  echo ""
  prompt_secret "Jira PAT" JIRA_PAT "Data Center PAT — used as Bearer token"

  # Basic format check: DC PATs are long alphanumeric strings
  if [ ${#JIRA_PAT} -lt 20 ]; then
    echo -e "${YELLOW}  ⚠  PAT looks short — ensure it is a full Data Center PAT${RESET}\n"
  fi

  JIRA_AUTH_MODE="pat"
else
  prompt_value "Jira Cloud URL" JIRA_BASE_URL \
    "e.g. https://yourcompany.atlassian.net"
  JIRA_BASE_URL="${JIRA_BASE_URL%/}"

  prompt_value "Atlassian account email" JIRA_EMAIL \
    "The email you log in to Jira Cloud with"

  echo "   Create API token at:"
  echo "   https://id.atlassian.com/manage-profile/security/api-tokens"
  echo "   (API tokens are different from PATs — use the link above)"
  echo ""
  prompt_secret "Jira Cloud API Token" JIRA_API_TOKEN \
    "Cloud API Token (not a PAT)"

  JIRA_AUTH_MODE="basic"
fi

prompt_value "Jira Project Key" JIRA_PROJECT_KEY \
  "e.g. PROJ, ENG, PLATFORM" "PROJ"

# ─────────────────────────────────────────────────────────────
# 3. Confluence (optional)
# ─────────────────────────────────────────────────────────────

echo -e "${BOLD}── 3. Confluence (optional — for Architect agent) ──${RESET}\n"
read -rp "   Configure Confluence? [y/N]: " conf_yn
CONFLUENCE_BASE_URL=""
CONFLUENCE_PAT=""
CONFLUENCE_SPACE_KEY=""
CONFLUENCE_AUTH_MODE="pat"

if [[ "$conf_yn" =~ ^[Yy]$ ]]; then
  prompt_choice "Confluence deployment?" CONF_TYPE \
    "Data Center / Server (PAT)" \
    "Cloud — atlassian.net (reuse Jira credentials)"

  if [ "$CONF_TYPE" = "Data Center / Server (PAT)" ]; then
    prompt_value "Confluence Base URL" CONFLUENCE_BASE_URL \
      "e.g. https://confluence.yourcompany.com"
    CONFLUENCE_BASE_URL="${CONFLUENCE_BASE_URL%/}"

    echo "   Create a PAT at:"
    echo "   ${CONFLUENCE_BASE_URL}/profile/settings → Personal Access Tokens"
    echo "   Required permissions: Space — View, Create, Edit"
    echo ""
    prompt_secret "Confluence PAT" CONFLUENCE_PAT "Data Center PAT"
    CONFLUENCE_AUTH_MODE="pat"
  else
    # Cloud — reuse Jira credentials
    CONFLUENCE_BASE_URL="${JIRA_BASE_URL}"
    CONFLUENCE_AUTH_MODE="basic"
    echo -e "${GREEN}  ✓ Will reuse Jira Cloud credentials for Confluence${RESET}\n"
  fi

  prompt_value "Confluence Space Key" CONFLUENCE_SPACE_KEY \
    "e.g. ENG, ARCH, PLATFORM (the ~KEY~ in your space URL)" "ENG"
fi

# ─────────────────────────────────────────────────────────────
# 4. Git Provider
# ─────────────────────────────────────────────────────────────

echo -e "${BOLD}── 4. Git Provider ───────────────────────────${RESET}\n"
prompt_choice "Git provider?" GIT_PROVIDER \
  "GitHub" \
  "GitLab"

GITHUB_PAT=""
GITHUB_REPO=""
GITLAB_PAT=""
GITLAB_PROJECT_ID=""
GITLAB_BASE_URL=""

if [ "$GIT_PROVIDER" = "GitHub" ]; then
  prompt_value "GitHub repository" GITHUB_REPO \
    "org/repo-name format, e.g. acme/backend"

  echo "   Create a fine-grained PAT at:"
  echo "   GitHub → Settings → Developer Settings → Fine-grained tokens"
  echo "   Required permissions:"
  echo "     • Contents          → Read & Write  (push branches)"
  echo "     • Pull requests     → Read & Write  (create PRs)"
  echo "     • Metadata          → Read-only     (required base)"
  echo "     • Actions (optional)→ Read-only     (view CI status)"
  echo "   Format: github_pat_... or ghp_..."
  echo ""
  prompt_secret "GitHub Fine-grained PAT" GITHUB_PAT \
    "Starts with github_pat_ or ghp_"

  # Format check
  if [[ ! "$GITHUB_PAT" =~ ^(ghp_|github_pat_) ]]; then
    echo -e "${YELLOW}  ⚠  PAT doesn't start with 'ghp_' or 'github_pat_' — verify it's a PAT, not a password${RESET}\n"
  fi

  prompt_value "Base branch" GITHUB_BASE_BRANCH \
    "Branch PRs merge into" "main"

else  # GitLab
  prompt_value "GitLab Base URL" GITLAB_BASE_URL \
    "e.g. https://gitlab.com or https://gitlab.yourcompany.com" \
    "https://gitlab.com"
  GITLAB_BASE_URL="${GITLAB_BASE_URL%/}"

  prompt_value "GitLab numeric project ID" GITLAB_PROJECT_ID \
    "Settings → General → Project ID (a number)"

  echo "   Create a PAT at: GitLab → Profile → Access Tokens"
  echo "   Required scopes: api, read_repository, write_repository"
  echo "   Format: glpat-..."
  echo ""
  prompt_secret "GitLab PAT" GITLAB_PAT "Starts with glpat-"

  if [[ ! "$GITLAB_PAT" =~ ^glpat- ]]; then
    echo -e "${YELLOW}  ⚠  GitLab PATs start with 'glpat-' — verify your token${RESET}\n"
  fi

  prompt_value "Base branch" GITHUB_BASE_BRANCH \
    "Branch MRs merge into" "main"
fi

# ─────────────────────────────────────────────────────────────
# 5. Agent configuration
# ─────────────────────────────────────────────────────────────

echo -e "${BOLD}── 5. Agent Models ───────────────────────────${RESET}\n"
prompt_choice "Coder Agent model" CODER_MODEL \
  "claude-sonnet-4-6" "gpt-4o" "gpt-4-turbo"

prompt_choice "Reviewer Agent model" REVIEWER_MODEL \
  "claude-opus-4-6" "gpt-4o" "o1-preview"

prompt_choice "Critic Agent model" CRITIC_MODEL \
  "gpt-4o" "claude-opus-4-6" "o1-preview"

echo -e "${BOLD}── 6. Local Repository ───────────────────────${RESET}\n"
prompt_value "Path to local repo clone" REPO_PATH \
  "Absolute or relative path to the repo agents will modify" "."

prompt_value "Max agent loop iterations" MAX_ITERATIONS \
  "How many coder→critic→reviewer cycles before escalating" "3"

# ─────────────────────────────────────────────────────────────
# Write .env
# ─────────────────────────────────────────────────────────────

cat > "$ENV_FILE" <<EOF
# =============================================================
# SDLC Agent Swarm — Environment Variables
# Generated by setup-tokens.sh on $(date)
# DO NOT COMMIT THIS FILE — it contains secrets
# =============================================================

# ── LLM Provider ──────────────────────────────────────────────
LLM_PROVIDER=anthropic   # or openai

# ── Anthropic ─────────────────────────────────────────────────
ANTHROPIC_API_KEY=${ANTHROPIC_API_KEY}
OPENAI_API_KEY=             # Optional — for GPT-4o agents
LLM_PROVIDER=${LLM_PROVIDER:-anthropic}

# ── Jira ──────────────────────────────────────────────────────
# JIRA_AUTH_MODE: 'pat' for Data Center/Server, 'basic' for Cloud
JIRA_AUTH_MODE=${JIRA_AUTH_MODE}
JIRA_BASE_URL=${JIRA_BASE_URL}
# Data Center / Server PAT (used when JIRA_AUTH_MODE=pat)
JIRA_PAT=${JIRA_PAT}
# Cloud credentials (used when JIRA_AUTH_MODE=basic)
JIRA_EMAIL=${JIRA_EMAIL}
JIRA_API_TOKEN=${JIRA_API_TOKEN}
JIRA_PROJECT_KEY=${JIRA_PROJECT_KEY}

# ── Confluence ────────────────────────────────────────────────
# CONFLUENCE_AUTH_MODE: 'pat' for DC/Server, 'basic' reuses Jira Cloud creds
CONFLUENCE_AUTH_MODE=${CONFLUENCE_AUTH_MODE}
CONFLUENCE_BASE_URL=${CONFLUENCE_BASE_URL}
# Data Center / Server PAT (used when CONFLUENCE_AUTH_MODE=pat)
CONFLUENCE_PAT=${CONFLUENCE_PAT}
CONFLUENCE_SPACE_KEY=${CONFLUENCE_SPACE_KEY}

# ── Git ───────────────────────────────────────────────────────
GIT_PROVIDER=${GIT_PROVIDER}
# GitHub fine-grained PAT (needs: Contents rw, Pull-requests rw, Metadata r)
GITHUB_PAT=${GITHUB_PAT}
GITHUB_REPO=${GITHUB_REPO}
GITHUB_BASE_BRANCH=${GITHUB_BASE_BRANCH:-main}
# GitLab PAT (needs: api, read_repository, write_repository)
GITLAB_PAT=${GITLAB_PAT}
GITLAB_PROJECT_ID=${GITLAB_PROJECT_ID}
GITLAB_BASE_URL=${GITLAB_BASE_URL}

# ── Agent Config ──────────────────────────────────────────────
CODER_MODEL=${CODER_MODEL}
REVIEWER_MODEL=${REVIEWER_MODEL}
CRITIC_MODEL=${CRITIC_MODEL}
REPO_PATH=${REPO_PATH}
MAX_ITERATIONS=${MAX_ITERATIONS}
EOF

# ─────────────────────────────────────────────────────────────
# .gitignore
# ─────────────────────────────────────────────────────────────

GITIGNORE_ENTRIES=(".env" ".env.backup" "agent-state.json" "/tmp/jira-*.json" "/tmp/pr-*.json" "/tmp/critic-*.json" "/tmp/review-*.json")

if [ -f ".gitignore" ]; then
  for entry in "${GITIGNORE_ENTRIES[@]}"; do
    grep -qF "$entry" .gitignore || echo "$entry" >> .gitignore
  done
  echo -e "${GREEN}  ✓ .gitignore updated${RESET}"
else
  printf '%s\n' "${GITIGNORE_ENTRIES[@]}" > .gitignore
  echo -e "${GREEN}  ✓ .gitignore created${RESET}"
fi

# ─────────────────────────────────────────────────────────────
# Token verification
# ─────────────────────────────────────────────────────────────

echo ""
echo -e "${BOLD}── Verifying tokens ──────────────────────────${RESET}"

# Source lib.sh to get check_* functions, then export env
set -a; source <(grep -v '^#' .env | grep -v '^$'); set +a

check_jira_token  || true

if [ -n "${CONFLUENCE_BASE_URL:-}" ]; then
  check_confluence_token || true
fi

if [ "$GIT_PROVIDER" = "GitHub" ] && [ -n "${GITHUB_PAT:-}" ]; then
  check_github_token || true
fi

if [ "$GIT_PROVIDER" = "GitLab" ] && [ -n "${GITLAB_PAT:-}" ]; then
  GL_STATUS=$(curl -sf -o /dev/null -w "%{http_code}" \
    -H "PRIVATE-TOKEN: ${GITLAB_PAT}" \
    "${GITLAB_BASE_URL}/api/v4/projects/${GITLAB_PROJECT_ID}" 2>/dev/null || echo "000")
  case "$GL_STATUS" in
    200) echo -e "  ${GREEN}✓ GitLab OK (HTTP 200)${RESET}" ;;
    401) echo -e "  ${RED}✗ GitLab 401 — PAT invalid or expired${RESET}" ;;
    403) echo -e "  ${RED}✗ GitLab 403 — PAT missing scopes (need: api, read_repository, write_repository)${RESET}" ;;
    404) echo -e "  ${RED}✗ GitLab 404 — project ID ${GITLAB_PROJECT_ID} not found${RESET}" ;;
    *)   echo -e "  ${RED}✗ GitLab returned HTTP ${GL_STATUS}${RESET}" ;;
  esac
fi

# ─────────────────────────────────────────────────────────────
# Done
# ─────────────────────────────────────────────────────────────

echo ""
echo -e "${BOLD}${GREEN}✅ Setup complete!${RESET}"
echo ""
echo "  Next steps:"
echo "  1. Open this folder in VS Code"
echo "  2. Install the GitHub Copilot extension"
echo "  3. Open Copilot Chat → switch to Agent Mode"
echo "  4. Type: @orchestrator PROJ-123"
echo ""
echo "  Token troubleshooting:"
echo "  • Jira PAT (DC): Profile → Personal Access Tokens → ensure not expired"
echo "  • Jira Cloud:    https://id.atlassian.com/manage-profile/security/api-tokens"
echo "  • Confluence PAT: Profile → Settings → Personal Access Tokens"
echo "  • GitHub PAT:    Settings → Developer Settings → Fine-grained tokens"
echo "  • GitLab PAT:    Profile → Access Tokens → ensure scopes are set"
echo ""
