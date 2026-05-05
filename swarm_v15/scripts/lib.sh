#!/usr/bin/env bash
# =============================================================
# lib.sh — Shared helpers sourced by all agents
# Usage: source scripts/lib.sh
# =============================================================

BOLD="\033[1m"
CYAN="\033[36m"
GREEN="\033[32m"
YELLOW="\033[33m"
RED="\033[31m"
RESET="\033[0m"

# ── Load .env (safe: skips blank lines and comments) ─────────
load_env() {
  [ ! -f ".env" ] && echo -e "${RED}❌ .env not found — run: bash scripts/setup-tokens.sh${RESET}" && exit 1
  set -a
  # shellcheck disable=SC1091
  source <(grep -v '^#' .env | grep -v '^$')
  set +a
}

# ── Validate required env vars ───────────────────────────────
require_vars() {
  local missing=0
  for VAR in "$@"; do
    if [ -z "${!VAR:-}" ]; then
      echo -e "${RED}❌ Missing required var: $VAR — run setup-tokens.sh${RESET}"
      missing=1
    fi
  done
  [ "$missing" -eq 1 ] && exit 1
}

# ── Build Jira auth header ────────────────────────────────────
# Writes to stdout: "Authorization: Bearer ..." or "Authorization: Basic ..."
jira_auth_header() {
  if [ "${JIRA_AUTH_MODE:-pat}" = "pat" ]; then
    echo "Authorization: Bearer ${JIRA_PAT}"
  else
    local b64
    b64=$(echo -n "${JIRA_EMAIL}:${JIRA_API_TOKEN}" | base64)
    echo "Authorization: Basic ${b64}"
  fi
}

# ── Validate Jira token ───────────────────────────────────────
check_jira_token() {
  local auth_header
  auth_header=$(jira_auth_header)
  local status
  status=$(curl -sf -o /dev/null -w "%{http_code}" \
    -H "$auth_header" \
    "${JIRA_BASE_URL}/rest/api/3/myself" 2>/dev/null || echo "000")

  case "$status" in
    200) echo -e "  ${GREEN}✓ Jira OK (HTTP 200)${RESET}" ;;
    401) echo -e "  ${RED}✗ Jira 401 — token invalid or expired${RESET}"; return 1 ;;
    403) echo -e "  ${RED}✗ Jira 403 — token lacks permissions${RESET}"; return 1 ;;
    404) echo -e "  ${RED}✗ Jira 404 — check JIRA_BASE_URL${RESET}"; return 1 ;;
    000) echo -e "  ${RED}✗ Jira unreachable — check JIRA_BASE_URL and network${RESET}"; return 1 ;;
    *)   echo -e "  ${RED}✗ Jira returned HTTP ${status}${RESET}"; return 1 ;;
  esac
}

# ── Validate GitHub token ─────────────────────────────────────
check_github_token() {
  [ -z "${GITHUB_PAT:-}" ] && return 0  # GitHub is optional
  local status
  status=$(curl -sf -o /dev/null -w "%{http_code}" \
    -H "Authorization: Bearer ${GITHUB_PAT}" \
    -H "Accept: application/vnd.github+json" \
    -H "X-GitHub-Api-Version: 2022-11-28" \
    "https://api.github.com/repos/${GITHUB_REPO}" 2>/dev/null || echo "000")

  case "$status" in
    200) echo -e "  ${GREEN}✓ GitHub OK (HTTP 200)${RESET}" ;;
    401) echo -e "  ${RED}✗ GitHub 401 — PAT invalid or expired (ghp_... or github_pat_...)${RESET}"; return 1 ;;
    403) echo -e "  ${RED}✗ GitHub 403 — PAT missing scopes: Contents(rw) Pull-requests(rw) Metadata(r)${RESET}"; return 1 ;;
    404) echo -e "  ${RED}✗ GitHub 404 — repo '${GITHUB_REPO}' not found or PAT can't see it${RESET}"; return 1 ;;
    000) echo -e "  ${RED}✗ GitHub unreachable — check network${RESET}"; return 1 ;;
    *)   echo -e "  ${RED}✗ GitHub returned HTTP ${status}${RESET}"; return 1 ;;
  esac
}

# ── Validate Confluence token ─────────────────────────────────
check_confluence_token() {
  [ -z "${CONFLUENCE_BASE_URL:-}" ] && return 0  # Confluence is optional

  local auth_header
  if [ "${CONFLUENCE_AUTH_MODE:-pat}" = "pat" ]; then
    auth_header="Authorization: Bearer ${CONFLUENCE_PAT}"
  else
    local b64
    b64=$(echo -n "${JIRA_EMAIL}:${JIRA_API_TOKEN}" | base64)
    auth_header="Authorization: Basic ${b64}"
  fi

  local status
  status=$(curl -sf -o /dev/null -w "%{http_code}" \
    -H "$auth_header" \
    "${CONFLUENCE_BASE_URL}/rest/api/space" 2>/dev/null || echo "000")

  case "$status" in
    200) echo -e "  ${GREEN}✓ Confluence OK (HTTP 200)${RESET}" ;;
    401) echo -e "  ${RED}✗ Confluence 401 — token invalid or expired${RESET}"; return 1 ;;
    403) echo -e "  ${RED}✗ Confluence 403 — token lacks space permissions${RESET}"; return 1 ;;
    404) echo -e "  ${RED}✗ Confluence 404 — check CONFLUENCE_BASE_URL${RESET}"; return 1 ;;
    000) echo -e "  ${RED}✗ Confluence unreachable — check CONFLUENCE_BASE_URL${RESET}"; return 1 ;;
    *)   echo -e "  ${RED}✗ Confluence returned HTTP ${status}${RESET}"; return 1 ;;
  esac
}

# ── Verify env step (used at top of every agent) ─────────────
verify_environment() {
  local required_vars=("JIRA_BASE_URL" "JIRA_PROJECT_KEY")
  load_env
  require_vars "${required_vars[@]}"

  if [ "${JIRA_AUTH_MODE:-pat}" = "pat" ]; then
    require_vars "JIRA_PAT"
  else
    require_vars "JIRA_EMAIL" "JIRA_API_TOKEN"
  fi
  echo -e "${GREEN}✓ Environment loaded${RESET}"
}
