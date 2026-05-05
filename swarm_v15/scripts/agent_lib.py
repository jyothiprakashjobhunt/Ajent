#!/usr/bin/env python3
"""
agent_lib.py — Shared helpers for all agents (v7)

New in v7:
  - Pluggable state backend (JSON / Redis / Postgres)
  - scan_secrets()       — hardcoded credential detection
  - dependency_scan()    — pip-audit / npm audit (SCA)
  - validate_input()     — input sanitisation helper
"""
from __future__ import annotations
import base64, json, os, re, sys, subprocess, urllib.error, urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ── State (delegates to state_manager if available) ───────────
STATE_FILE = "agent-state.json"

def _backend():
    try:
        from state_manager import get_state_manager
        return get_state_manager()
    except Exception:
        return None

def load_state() -> dict[str, Any]:
    b = _backend()
    if b:
        tid = os.environ.get("TICKET_ID", "")
        if tid:
            return b.load(tid)
    try:
        return json.loads(Path(STATE_FILE).read_text())
    except FileNotFoundError:
        return {}

def save_state(state: dict[str, Any]) -> None:
    b = _backend()
    tid = state.get("ticket_id", "")
    if b and tid:
        b.save(tid, state)
        return
    Path(STATE_FILE).write_text(json.dumps(state, indent=2))

def log_event(state: dict[str, Any], event: str) -> None:
    state.setdefault("pipeline_log", []).append(
        {"time": datetime.now(timezone.utc).isoformat(), "event": event}
    )

def assert_state_status(state: dict[str, Any], required: str, hint: str) -> None:
    current = state.get("status", "")
    if current != required:
        print(f"❌ Status is '{current}', needs '{required}'\n   {hint}")
        sys.exit(1)

# ── Auth ──────────────────────────────────────────────────────
def jira_auth_header() -> str:
    if os.environ.get("JIRA_AUTH_MODE", "pat") == "pat":
        pat = os.environ.get("JIRA_PAT", "")
        if not pat: raise EnvironmentError("JIRA_PAT not set — run setup-tokens.sh")
        return f"Bearer {pat}"
    email = os.environ.get("JIRA_EMAIL", "")
    token = os.environ.get("JIRA_API_TOKEN", "")
    if not email or not token: raise EnvironmentError("JIRA_EMAIL and JIRA_API_TOKEN must be set")
    return f"Basic {base64.b64encode(f'{email}:{token}'.encode()).decode()}"

def confluence_auth_header() -> str:
    if os.environ.get("CONFLUENCE_AUTH_MODE", "pat") == "pat":
        pat = os.environ.get("CONFLUENCE_PAT", "")
        if not pat: raise EnvironmentError("CONFLUENCE_PAT not set — run setup-tokens.sh")
        return f"Bearer {pat}"
    return jira_auth_header()

def github_auth_header() -> str:
    pat = os.environ.get("GITHUB_PAT", "")
    if not pat: raise EnvironmentError("GITHUB_PAT not set — run setup-tokens.sh")
    return f"Bearer {pat}"

# ── HTTP ──────────────────────────────────────────────────────
_GH_HEADERS = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}

_HTTP_TIMEOUT = int(os.environ.get("HTTP_TIMEOUT_SEC", "30"))

def _http(url: str, *, method: str = "GET", headers: dict | None = None, body: Any = None) -> Any:
    data = json.dumps(body).encode() if body is not None else None
    req  = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=_HTTP_TIMEOUT) as resp:
            return json.loads(resp.read())
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:400]
        raise RuntimeError(f"HTTP {exc.code} {exc.reason} — {url}\n{detail}") from exc

def jira_get(path: str) -> Any:
    return _http(f"{os.environ['JIRA_BASE_URL'].rstrip('/')}{path}",
                 headers={"Authorization": jira_auth_header()})

def jira_post(path: str, body: Any) -> Any:
    return _http(f"{os.environ['JIRA_BASE_URL'].rstrip('/')}{path}",
                 method="POST", headers={"Authorization": jira_auth_header()}, body=body)

def post_jira_comment(ticket_id: str, text: str) -> None:
    lines = text.strip().split("\n")
    jira_post(f"/rest/api/3/issue/{ticket_id}/comment", {"body": {"type": "doc", "version": 1,
        "content": [{"type": "paragraph", "content": [{"type": "text", "text": l}]} for l in lines if l]}})

def transition_jira_issue(ticket_id: str, target_name: str) -> bool:
    transitions = jira_get(f"/rest/api/3/issue/{ticket_id}/transitions")["transitions"]
    match = next((t for t in transitions if t["name"].lower() == target_name.lower()), None)
    if not match: return False
    jira_post(f"/rest/api/3/issue/{ticket_id}/transitions", {"transition": {"id": match["id"]}})
    return True

def github_get(path: str) -> Any:
    return _http(f"https://api.github.com{path}",
                 headers={**_GH_HEADERS, "Authorization": github_auth_header()})

def github_post(path: str, body: Any) -> Any:
    return _http(f"https://api.github.com{path}", method="POST",
                 headers={**_GH_HEADERS, "Authorization": github_auth_header()}, body=body)

# ── Ticket parsing ────────────────────────────────────────────
_STOPWORDS = {"with","that","this","from","have","will","when","then",
              "given","should","must","user","test","code","return"}

def adf_to_text(node: Any) -> str:
    if isinstance(node, str): return node
    if not isinstance(node, dict): return ""
    if node.get("type") == "text": return node.get("text", "")
    text = "".join(adf_to_text(c) for c in node.get("content", []))
    if node.get("type") in ("paragraph","heading","listItem","bulletList"): text += "\n"
    return text

def extract_acceptance_criteria(description: str) -> list[str]:
    ac = re.search(r"(?:acceptance criteria|ac\b)[:\s]*\n((?:[-*•\d.][\s].+\n?)+)",
                   description, re.IGNORECASE | re.MULTILINE)
    if ac:
        return [re.sub(r"^[-*•\d.]+\s*","",l).strip() for l in ac.group(1).split("\n") if l.strip()]
    bdd = re.findall(r"(?:Given|When|Then|And)\s+.+", description, re.IGNORECASE)
    if bdd: return [b.strip() for b in bdd]
    bullets = re.findall(r"^[-*•]\s+(.+)$", description, re.MULTILINE)
    if bullets: return [b.strip() for b in bullets]
    return ["Implement as described in the ticket"]

def classify_ticket_type(fields: dict[str, Any]) -> str:
    it = fields.get("issuetype", {}).get("name", "Task").lower()
    sl = fields.get("summary", "").lower()
    if any(t in it for t in ("story","epic","feature")): return "story"
    if any(t in it for t in ("bug","defect")): return "bug"
    if any(t in it for t in ("spike","research")): return "spike"
    if any(w in sl for w in ("refactor","clean up","improve","optimise","optimize")): return "refactor"
    return "task"

# ── Repo helpers ──────────────────────────────────────────────
_SKIP_DIRS       = {".git","node_modules","__pycache__","venv",".venv","dist","build"}
_CODE_EXTENSIONS = (".py",".ts",".js",".java",".go",".rb",".kt",".rs")

def score_relevant_files(root: str, keywords: set[str],
                          max_files: int = 8, read_bytes: int = 6000) -> list[tuple[int, str, str]]:
    scored: list[tuple[int, str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _SKIP_DIRS]
        for fname in filenames:
            if not any(fname.endswith(e) for e in _CODE_EXTENSIONS): continue
            fpath = os.path.join(dirpath, fname)
            rel   = os.path.relpath(fpath, root)
            score = sum(1 for w in keywords if w in rel.lower())
            try:
                score += sum(2 for w in keywords if w in Path(fpath).read_text(errors="replace")[:read_bytes].lower())
            except OSError: pass
            if score > 0: scored.append((score, rel, fpath))
    return sorted(scored, reverse=True)[:max_files]

def extract_keywords(state: dict[str, Any]) -> set[str]:
    text = state.get("summary","") + " " + " ".join(state.get("acceptance_criteria",[]))
    return set(re.findall(r"\b[a-zA-Z]{4,}\b", text.lower())) - _STOPWORDS

def detect_tech_stack(root: str) -> list[str]:
    indicators = {"Python":["requirements.txt","setup.py","pyproject.toml"],
                  "Node/JS":["package.json"],"TypeScript":["tsconfig.json"],
                  "Java":["pom.xml","build.gradle"],"Go":["go.mod"],"Ruby":["Gemfile"],"Rust":["Cargo.toml"]}
    return [lang for lang, files in indicators.items()
            if any(os.path.exists(os.path.join(root, f)) for f in files)]

# ── Security helpers (Improvement #5) ────────────────────────
_SECRET_PATTERNS = [
    (re.compile(r"(?i)(api[_-]?key|apikey)\s*[:=]\s*[\"']?([a-zA-Z0-9_\-]{20,})"), "API Key"),
    (re.compile(r"(?i)(password|passwd|secret)\s*[:=]\s*[\"']?(\S{8,})"),           "Password/Secret"),
    (re.compile(r"ghp_[a-zA-Z0-9]{36}"),                                             "GitHub PAT (ghp_)"),
    (re.compile(r"github_pat_[a-zA-Z0-9_]{82}"),                                     "GitHub Fine-grained PAT"),
    (re.compile(r"glpat-[a-zA-Z0-9_\-]{20,}"),                                       "GitLab PAT"),
    (re.compile(r"sk-ant-[a-zA-Z0-9\-_]{40,}"),                                      "Anthropic Key"),
    (re.compile(r"-----BEGIN (RSA|EC|OPENSSH) PRIVATE KEY-----"),                     "Private Key"),
    (re.compile(r"AKIA[0-9A-Z]{16}"),                                                 "AWS Key ID"),
    (re.compile(r"xox[baprs]-[0-9A-Za-z\-]{10,}"),                                   "Slack Token"),
]
_SECRET_SKIP = {"setup-tokens.sh", "lib.sh",
                "coder-agent.md", "critic-agent.md", "reviewer-agent.md",
                "orchestrator-agent.md", "github-agent.md", "architect-agent.md",
                "tester-agent.md", "deploy-agent.md"}

def scan_secrets(root: str) -> list[dict[str, str]]:
    """Scan source files for hardcoded secrets. Returns list of {file,line,label}."""
    hits: list[dict[str, str]] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in (_SKIP_DIRS | {".env"})]
        for fname in filenames:
            if fname in _SECRET_SKIP: continue
            fpath = os.path.join(dirpath, fname)
            try:
                content = Path(fpath).read_text(errors="replace")
                for pattern, label in _SECRET_PATTERNS:
                    for match in pattern.finditer(content):
                        line_no = content[:match.start()].count("\n") + 1
                        hits.append({"file": os.path.relpath(fpath, root),
                                     "line": str(line_no), "label": label})
            except OSError: pass
    return hits

def validate_input(value: Any, name: str, *, min_len: int = 0, pattern: str | None = None) -> str:
    """Validate and return a string input, raising ValueError if invalid."""
    if value is None: raise ValueError(f"{name} is required")
    s = str(value).strip()
    if len(s) < min_len: raise ValueError(f"{name} must be at least {min_len} characters")
    if pattern and not re.fullmatch(pattern, s): raise ValueError(f"{name} does not match expected format")
    return s

def dependency_scan(root: str) -> list[dict[str, str]]:
    """Run pip-audit or npm audit and return list of {package,version,vulnerability,description}."""
    vulns: list[dict[str, str]] = []
    # Python
    req_file = os.path.join(root, "requirements.txt")
    if os.path.exists(req_file):
        try:
            r = subprocess.run(["pip-audit","-r",req_file,"--format","json"],
                               capture_output=True, text=True, timeout=60)
            if r.stdout:
                for dep in json.loads(r.stdout).get("dependencies",[]):
                    for vuln in dep.get("vulns",[]):
                        vulns.append({"package":dep["name"],"version":dep["version"],
                                      "vulnerability":vuln.get("id","?"),
                                      "description":vuln.get("description","")[:120]})
        except Exception: pass
    # Node
    if os.path.exists(os.path.join(root,"package.json")):
        try:
            r = subprocess.run(["npm","audit","--json"], capture_output=True,
                               text=True, cwd=root, timeout=60)
            if r.stdout:
                for pkg, info in json.loads(r.stdout).get("vulnerabilities",{}).items():
                    for via in info.get("via",[]):
                        if isinstance(via, dict):
                            vulns.append({"package":pkg,"version":info.get("range","?"),
                                          "vulnerability":via.get("url","npm-audit"),
                                          "description":via.get("title","")[:120]})
        except Exception: pass
    return vulns
