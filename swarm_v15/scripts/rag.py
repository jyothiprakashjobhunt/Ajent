#!/usr/bin/env python3
"""
rag.py — RAG context builder for agents (v10)

v10 additions:
  - AST-level chunking: extracts function/class definitions rather than raw
    byte slices, giving agents focused, complete code units. Uses regex-based
    extraction (no tree-sitter required — zero new dependencies).
  - chunk_file() returns individual function/class chunks scored independently
    so the top-N slots are filled with the most relevant code units, not just
    the most relevant files.
  - _confluence_docs() adds 30 s timeout via socket.setdefaulttimeout()

Builds a ContextBundle injected into agent prompts with:
  - Relevant code chunks (scored by keyword relevance, AST-chunked)
  - Confluence documentation (if configured)
  - Project conventions from README / CONTRIBUTING
  - Code patterns from memory
  - Prior mistakes and architectural decisions
"""
from __future__ import annotations
import json, logging, os, re, socket, urllib.request, urllib.error
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

MAX_SNIPPET_BYTES = 3000
MAX_SNIPPETS      = 6
MAX_DOC_CHARS     = 3000
STOPWORDS         = {"with","that","this","from","have","will","when","then",
                     "given","should","must","user","test","code","return",
                     "function","class","import","using","create","update"}
SKIP_DIRS         = {".git","node_modules","__pycache__","venv",".venv","dist","build"}
CODE_EXT          = (".py",".ts",".js",".java",".go",".rb",".kt",".rs")
EXT_LANG          = {".py":"python",".ts":"typescript",".js":"javascript",
                     ".java":"java",".go":"go",".rb":"ruby",".kt":"kotlin",".rs":"rust"}

log = logging.getLogger("rag")


@dataclass
class CodeSnippet:
    rel_path: str; content: str; score: int; language: str


@dataclass
class ContextBundle:
    ticket_id:      str
    ticket_type:    str
    _state:         dict              = field(default_factory=dict, repr=False)
    snippets:       list[CodeSnippet] = field(default_factory=list)
    conventions:    str               = ""
    docs:           list[str]         = field(default_factory=list)
    patterns:       list[str]         = field(default_factory=list)
    tech_stack:     list[str]         = field(default_factory=list)
    prior_mistakes:  list[str]         = field(default_factory=list)
    decisions:       list[dict]        = field(default_factory=list)
    similar_cases:   list[dict]        = field(default_factory=list)

    @property
    def prompt_section(self) -> str:
        parts = [f"<!-- RAG CONTEXT: {self.ticket_id} ({self.ticket_type}) -->"]
        # Planner context — execution strategy, risks, impacted files
        exec_strategy = getattr(self, "_state", {}).get("execution_strategy", "")
        risks         = getattr(self, "_state", {}).get("risks", [])
        impacted      = getattr(self, "_state", {}).get("impacted_files", [])
        impl_order    = getattr(self, "_state", {}).get("impl_order", [])
        if exec_strategy:
            parts.append(f"\n### Execution Strategy\n{exec_strategy}")
        if impl_order:
            parts.append("\n### Implementation Order\n" + " → ".join(impl_order))
        if risks:
            high = [r for r in risks if r.get("severity") == "high"]
            if high:
                parts.append("\n### ⚠️ High Risks\n" +
                    "\n".join(f"- {r['description']} → {r.get('mitigation','?')}" for r in high))
        if impacted:
            parts.append("\n### Planner: Files to Change\n" +
                "\n".join(f"- [{f['change_type']}] {f['path']}: {f['reason']}" for f in impacted[:8]))
        if self.tech_stack:
            parts.append(f"\n### Tech Stack\n{', '.join(self.tech_stack)}")
        if self.conventions:
            parts.append(f"\n### Project Conventions\n{self.conventions[:800]}")
        if self.similar_cases:
            parts.append("\n### Similar Past Cases (learn from these)")
            for case in self.similar_cases[:4]:
                resolved = "✅ Resolved" if case.get("resolved") else "❌ Escalated"
                occ = case.get("occurrences", 1)
                ctx_summary = case.get("context", {}).get("summary", "")
                parts.append(
                    f"  - [{resolved}] (seen {occ}x) {case['description'][:120]}"
                    + (f"\n    Context: {ctx_summary[:80]}" if ctx_summary else "")
                )
        if self.prior_mistakes:
            parts.append("\n### Known Pitfalls to Avoid\n" +
                         "\n".join(f"- {m}" for m in self.prior_mistakes))
        if self.decisions:
            parts.append("\n### Past Architectural Decisions\n" +
                         "\n".join(f"- [{d['ticket_id']}] {d['decision']}" for d in self.decisions))
        if self.patterns:
            parts.append("\n### Code Patterns in Use\n" + "\n".join(self.patterns))
        if self.docs:
            parts.append("\n### Relevant Documentation\n" +
                         "\n---\n".join(self.docs)[:MAX_DOC_CHARS])
        if self.snippets:
            parts.append("\n### Relevant Code")
            for s in self.snippets:
                parts.append(f"\n#### {s.rel_path}  (score:{s.score})\n"
                              f"```{s.language}\n{s.content}\n```")
        parts.append("\n<!-- END RAG CONTEXT -->")
        return "\n".join(parts)

    def summary(self) -> str:
        return (f"RAG: {len(self.snippets)} chunks | {len(self.docs)} docs | "
                f"{len(self.patterns)} patterns | {len(self.prior_mistakes)} pitfalls")


# ── AST-level chunking (regex-based, zero deps) ───────────────
# Patterns that identify the start of a top-level code unit per language
_CHUNK_PATTERNS: dict[str, str] = {
    "python":     r"^(?:class |def |async def )\S",
    "typescript": r"^(?:export (?:default )?(?:class|function|const|async)|class |function )",
    "javascript": r"^(?:export |module\.exports|class |function )",
    "java":       r"^    (?:public|private|protected|static).*(?:class |void |[A-Z]\w+\()",
    "go":         r"^func ",
    "ruby":       r"^(?:def |class |module )",
    "kotlin":     r"^(?:fun |class |object |data class )",
    "rust":       r"^(?:pub |fn |impl |struct |enum |trait )",
}


def chunk_file(content: str, language: str) -> list[str]:
    """
    Split source file into logical chunks at function/class boundaries.
    Falls back to returning the whole file as one chunk if no pattern matches.
    Each chunk is capped at MAX_SNIPPET_BYTES characters.
    """
    pattern = _CHUNK_PATTERNS.get(language)
    if not pattern:
        return [content[:MAX_SNIPPET_BYTES]]

    lines   = content.splitlines(keepends=True)
    chunks:  list[str] = []
    current: list[str] = []

    for line in lines:
        if re.match(pattern, line) and current:
            chunks.append("".join(current)[:MAX_SNIPPET_BYTES])
            current = [line]
        else:
            current.append(line)

    if current:
        chunks.append("".join(current)[:MAX_SNIPPET_BYTES])

    return chunks if chunks else [content[:MAX_SNIPPET_BYTES]]


class RAGContext:
    def __init__(self, state: dict[str, Any], repo_root: str = ".") -> None:
        self.state     = state
        self.repo_root = Path(repo_root)
        self.keywords  = self._keywords()

    def build(self) -> ContextBundle:
        bundle = ContextBundle(ticket_id=self.state.get("ticket_id",""),
                               ticket_type=self.state.get("ticket_type","task"),
                               _state=self.state)
        bundle.tech_stack     = _detect_stack(self.repo_root)
        bundle.conventions    = self._conventions()
        bundle.snippets       = self._snippets()
        bundle.docs           = self._confluence_docs()
        bundle.patterns       = self._patterns(bundle.tech_stack)
        bundle.prior_mistakes = self.state.get("prior_mistakes",[])
        bundle.decisions      = self.state.get("past_decisions",[])
        bundle.similar_cases  = self._similar_cases()
        log.info("  🔍 %s", bundle.summary())
        return bundle

    def build_for_agent(self, agent: str) -> ContextBundle:
        b = self.build()
        if   agent == "critic":   b.snippets = b.snippets[:3]; b.docs = []
        elif agent == "reviewer": b.conventions = ""
        elif agent == "architect":b.snippets = b.snippets[:3]
        return b

    def _keywords(self) -> set[str]:
        text = " ".join([self.state.get("summary",""),
                         self.state.get("description","")[:400],
                         *self.state.get("acceptance_criteria",[])])
        return set(re.findall(r"\b[a-zA-Z]{4,}\b", text.lower())) - STOPWORDS

    def _snippets(self) -> list[CodeSnippet]:
        """
        AST-chunked snippet retrieval.
        Each file is split into function/class chunks; each chunk is scored
        independently so the best units across the whole repo fill the slots.
        """
        scored: list[tuple[int, str, str, str]] = []  # score, rel_path+chunk_id, chunk, lang

        for dirpath, dirnames, filenames in os.walk(self.repo_root):
            dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
            for fname in filenames:
                ext = Path(fname).suffix
                if ext not in CODE_EXT:
                    continue
                fpath = Path(dirpath) / fname
                rel   = str(fpath.relative_to(self.repo_root))
                lang  = EXT_LANG.get(ext, "text")

                try:
                    full_content = fpath.read_text(errors="replace")
                except OSError:
                    continue

                # Score at file level first (path relevance)
                file_score = sum(1 for kw in self.keywords if kw in rel.lower())

                # Chunk and score each unit individually
                chunks = chunk_file(full_content, lang)
                for idx, chunk in enumerate(chunks):
                    chunk_score = file_score + sum(
                        2 for kw in self.keywords if kw in chunk.lower()
                    )
                    if chunk_score > 0:
                        label = f"{rel}#chunk{idx}" if len(chunks) > 1 else rel
                        scored.append((chunk_score, label, chunk, lang))

        scored.sort(reverse=True)
        return [
            CodeSnippet(label, chunk, score, lang)
            for score, label, chunk, lang in scored[:MAX_SNIPPETS]
        ]

    def _conventions(self) -> str:
        parts: list[str] = []
        for fname in ("CONTRIBUTING.md","README.md","docs/ARCHITECTURE.md","pyproject.toml"):
            p = self.repo_root / fname
            if p.exists():
                content = p.read_text(errors="replace")
                section = re.search(
                    r"#{1,3}\s*(?:Convention|Code Style|Architecture|Pattern).*?\n(.*?)(?=\n#{1,3}|\Z)",
                    content, re.IGNORECASE | re.DOTALL)
                parts.append(f"# {fname}\n{section.group(1).strip()[:600] if section else content[:300]}")
        return "\n\n".join(parts)

    def _confluence_docs(self) -> list[str]:
        conf_base = os.environ.get("CONFLUENCE_BASE_URL","")
        if not conf_base:
            return []
        try:
            from agent_lib import confluence_auth_header
            import urllib.parse
            terms = " OR ".join(f'text~"{kw}"' for kw in list(self.keywords)[:5])
            cql   = f"space=\"{os.environ.get('CONFLUENCE_SPACE_KEY','ENG')}\" AND ({terms})"
            url   = (f"{conf_base}/rest/api/content/search"
                     f"?cql={urllib.parse.quote(cql)}&limit=3&expand=body.storage")
            req   = urllib.request.Request(
                url,
                headers={"Authorization": confluence_auth_header(), "Accept": "application/json"},
            )
            # 30 s timeout so a slow Confluence never hangs the pipeline
            old_timeout = socket.getdefaulttimeout()
            socket.setdefaulttimeout(30)
            try:
                with urllib.request.urlopen(req) as r:
                    results = json.loads(r.read())
            finally:
                socket.setdefaulttimeout(old_timeout)

            docs: list[str] = []
            for page in results.get("results",[]):
                raw   = page.get("body",{}).get("storage",{}).get("value","")
                plain = re.sub(r"\s+"," ", re.sub(r"<[^>]+>"," ", raw)).strip()[:1500]
                docs.append(f"**{page.get('title','')}**\n{plain}")
            return docs
        except Exception:
            return []

    def _similar_cases(self) -> list[dict]:
        """
        Query memory for cases semantically similar to the current ticket.
        Returns enriched records with resolution status and occurrence count.
        """
        try:
            from memory import AgentMemory
            mem   = AgentMemory()
            query = (
                f"{self.state.get('ticket_type','task')}: "
                f"{self.state.get('summary','')} "
                f"{' '.join(self.state.get('acceptance_criteria',[])[:2])}"
            )
            return mem.search_similar_cases(query, top_k=4)
        except Exception:
            return []

    def _patterns(self, tech_stack: list[str]) -> list[str]:
        try:
            from memory import AgentMemory
            mem      = AgentMemory()
            patterns: list[str] = []
            for tech in tech_stack:
                for p in mem.recall_patterns(tech, top_n=3):
                    patterns.append(f"**{p['name']}** ({tech}): {p['description']}")
            return patterns[:5]
        except Exception:
            return []


def _detect_stack(root: Path) -> list[str]:
    indicators = {
        "Python":     ["requirements.txt","pyproject.toml"],
        "Node/JS":    ["package.json"],
        "TypeScript": ["tsconfig.json"],
        "Java":       ["pom.xml"],
        "Go":         ["go.mod"],
        "Ruby":       ["Gemfile"],
        "Rust":       ["Cargo.toml"],
    }
    return [lang for lang, files in indicators.items()
            if any((root/f).exists() for f in files)]


if __name__ == "__main__":
    import sys
    sys.path.insert(0, "scripts")
    from agent_lib import load_state
    state = load_state()
    if not state:
        print("No state — run @orchestrator first")
        sys.exit(1)
    bundle = RAGContext(state, os.environ.get("REPO_PATH",".")).build()
    print(bundle.prompt_section[:3000])
