#!/usr/bin/env python3
"""
memory.py — Agent memory system (v10)

Three memory stores:
  mistakes  — failures keyed by ticket_type:agent
  patterns  — successful code patterns per tech stack
  decisions — architect decisions recalled by coder

v10 additions:
  - recall_mistakes_semantic() — FAISS vector search over mistake embeddings
    (falls back to keyword scan if sentence-transformers/faiss not installed)
  - _rebuild_faiss_index()     — rebuilds index on every store_mistake() call
  - VECTOR_MEMORY=1 env var    — opt-in (off by default so zero new deps required)

Usage:
    from memory import AgentMemory
    mem = AgentMemory()
    mem.store_mistake("story", "coder", "Forgot FK index on new column")
    mistakes = mem.recall_mistakes_semantic("missing database index")  # semantic
    mistakes = mem.recall_mistakes("story")                            # keyword fallback
"""
from __future__ import annotations
import json, logging, os, re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

log = logging.getLogger("memory")

MEMORY_DIR     = Path("memory")
MEMORY_FILE    = MEMORY_DIR / "agent_memory.json"
PATTERNS_FILE  = MEMORY_DIR / "patterns.json"
DECISIONS_FILE = MEMORY_DIR / "decisions.json"
FAISS_INDEX    = MEMORY_DIR / "mistakes.faiss"
FAISS_META     = MEMORY_DIR / "mistakes_meta.json"
TOP_N          = 5


def _vector_enabled() -> bool:
    return os.environ.get("VECTOR_MEMORY", "0") == "1"


class AgentMemory:
    """
    Three memory stores:
      mistakes  — failures/causes keyed by ticket_type:agent
      patterns  — successful code patterns per tech stack
      decisions — architect decisions recalled by coder
    """
    def __init__(self) -> None:
        MEMORY_DIR.mkdir(exist_ok=True)
        self._mistakes  = self._load(MEMORY_FILE)
        self._patterns  = self._load(PATTERNS_FILE)
        self._decisions = self._load(DECISIONS_FILE)
        self._st        = None
        self._faiss_idx = None
        self._faiss_meta: list[str] = []
        if _vector_enabled():
            self._init_vector_store()

    # ── Vector store ──────────────────────────────────────────
    def _init_vector_store(self) -> None:
        """Initialise sentence-transformers + FAISS. Silently disables if not installed."""
        try:
            from sentence_transformers import SentenceTransformer
            import faiss, numpy as np
            self._st    = SentenceTransformer("all-MiniLM-L6-v2")
            self._faiss = faiss
            self._np    = np
            if FAISS_INDEX.exists() and FAISS_META.exists():
                self._faiss_idx  = faiss.read_index(str(FAISS_INDEX))
                self._faiss_meta = json.loads(FAISS_META.read_text())
                log.info("FAISS index loaded: %d embeddings", len(self._faiss_meta))
            else:
                self._rebuild_faiss_index()
        except ImportError:
            log.info(
                "Vector memory disabled — install with: "
                "pip install sentence-transformers faiss-cpu"
            )
            self._st = None

    def _rebuild_faiss_index(self) -> None:
        """Rebuild FAISS L2 index from all stored mistake descriptions."""
        if not self._st:
            return
        descriptions: list[str] = [
            e["description"]
            for entries in self._mistakes.values()
            for e in entries
        ]
        if not descriptions:
            return
        vecs = self._st.encode(descriptions, show_progress_bar=False)
        dim  = vecs.shape[1]
        idx  = self._faiss.IndexFlatL2(dim)
        idx.add(self._np.array(vecs, dtype="float32"))
        self._faiss.write_index(idx, str(FAISS_INDEX))
        FAISS_META.write_text(json.dumps(descriptions))
        self._faiss_idx  = idx
        self._faiss_meta = descriptions
        log.info("FAISS index rebuilt: %d embeddings", len(descriptions))

    def recall_mistakes_semantic(self, query: str, top_k: int = TOP_N) -> list[str]:
        """
        Semantic recall: finds mistakes similar in meaning to query.
        Falls back to keyword recall if FAISS unavailable.
        """
        if not self._st or self._faiss_idx is None or not self._faiss_meta:
            ticket_type = query.split(":")[0] if ":" in query else "task"
            return self.recall_mistakes(ticket_type)
        try:
            q_vec = self._st.encode([query], show_progress_bar=False)
            D, I  = self._faiss_idx.search(
                self._np.array(q_vec, dtype="float32"), top_k
            )
            return [
                self._faiss_meta[i]
                for i in I[0]
                if 0 <= i < len(self._faiss_meta)
            ]
        except Exception as exc:
            log.warning("FAISS search failed (%s) — falling back to keyword recall", exc)
            return self.recall_mistakes(query)

    # ── Mistakes ──────────────────────────────────────────────
    def store_mistake(self, ticket_type: str, agent: str,
                      description: str, context: dict | None = None) -> None:
        key = f"{ticket_type}:{agent}"
        self._mistakes.setdefault(key, []).append(
            {"description": description, "context": context or {},
             "timestamp": _now(), "occurrences": 1})
        self._dedupe(key)
        self._save(MEMORY_FILE, self._mistakes)
        if self._st:
            self._rebuild_faiss_index()

    def recall_mistakes(self, ticket_type: str, agent: str | None = None) -> list[str]:
        results: list[tuple[int, str]] = []
        for key, entries in self._mistakes.items():
            kt, ag = key.split(":", 1)
            if kt != ticket_type: continue
            if agent and ag != agent: continue
            for e in entries:
                results.append((e.get("occurrences", 1), e["description"]))
        results.sort(reverse=True)
        return [d for _, d in results[:TOP_N]]

    def store_success(self, state: dict) -> None:
        for item in state.get("reviewer_feedback",[]) + state.get("critic_feedback",[]):
            if len(item) > 20:
                self.store_mistake(state.get("ticket_type","task"), "resolved",
                                   f"Was flagged but fixed: {item}")

    def store_failure(self, state: dict) -> None:
        for item in state.get("reviewer_feedback",[]) + state.get("critic_feedback",[]):
            self.store_mistake(state.get("ticket_type","task"), "escalated", item)

    # ── Architectural decisions ───────────────────────────────
    def store_decision(self, ticket_id: str, ticket_type: str, summary: str,
                       decision: str, rationale: str, tech_stack: list[str]|None=None) -> None:
        record = {"ticket_id": ticket_id, "ticket_type": ticket_type, "summary": summary,
                  "decision": decision, "rationale": rationale,
                  "tech_stack": tech_stack or [], "timestamp": _now()}
        self._decisions.setdefault(ticket_type, []).append(record)
        self._decisions[ticket_type] = self._decisions[ticket_type][-50:]
        self._save(DECISIONS_FILE, self._decisions)

    def recall_decisions(self, ticket_type: str,
                         keywords: set[str]|None=None, top_n: int=3) -> list[dict]:
        candidates = self._decisions.get(ticket_type, [])
        if not candidates: return []
        if not keywords: return candidates[-top_n:]
        def score(r: dict) -> int:
            text = (r.get("summary","") + " " + r.get("decision","")).lower()
            return sum(1 for kw in keywords if kw in text)
        return [r for r in sorted(candidates, key=score, reverse=True) if score(r) > 0][:top_n]

    # ── Code patterns ─────────────────────────────────────────
    def store_pattern(self, tech: str, name: str, description: str, example: str) -> None:
        rec = {"name": name, "description": description, "example": example,
               "uses": 1, "timestamp": _now()}
        stack = self._patterns.setdefault(tech, {})
        if name in stack: stack[name]["uses"] += 1
        else: stack[name] = rec
        self._save(PATTERNS_FILE, self._patterns)

    def recall_patterns(self, tech: str, top_n: int = 5) -> list[dict]:
        return sorted(self._patterns.get(tech, {}).values(),
                      key=lambda p: p.get("uses",1), reverse=True)[:top_n]


    # ── Similar cases (improvement #3) ───────────────────────
    def store_outcome(self, state: dict) -> None:
        """
        Store a rich outcome record (success or failure) including what
        worked, what didn't, and how it was resolved.
        Called after every ticket completion so future tickets benefit.
        """
        ticket_type = state.get("ticket_type", "task")
        summary     = state.get("summary", "")[:120]
        status      = state.get("status", "")
        iterations  = state.get("iteration", 0)
        feedbacks   = state.get("reviewer_feedback",[]) + state.get("critic_feedback",[])
        subtasks    = state.get("subtasks", [])

        if status in ("PR_READY", "DONE"):
            # Successful ticket — store what was learned
            for fb in feedbacks:
                if len(fb) > 20:
                    self.store_mistake(ticket_type, "resolved",
                                       f"[FIXED after {iterations} iter] {fb}",
                                       {"summary": summary, "resolved": True})
            if subtasks:
                self.store_pattern(
                    state.get("tech_stack_detected", "General"),
                    f"subtask_decomp_{ticket_type}",
                    f"Decomposition pattern for {ticket_type}: {len(subtasks)} subtasks",
                    str(subtasks[:3]),
                )
        else:
            # Failed ticket — store what blocked it
            for fb in feedbacks:
                self.store_mistake(ticket_type, "escalated",
                                   f"[ESCALATED] {fb}",
                                   {"summary": summary, "iterations": iterations})

    def search_similar_cases(self, query: str, top_k: int = 5) -> list[dict]:
        """
        Return similar past cases with outcome context (what failed, what fixed it).
        Used by _build_user_prompt to inject actionable institutional knowledge.

        Returns list of dicts: {description, resolved, occurrences, context}
        """
        # Use semantic search if available, else keyword
        if self._st and self._faiss_idx and self._faiss_meta:
            try:
                q_vec = self._st.encode([query], show_progress_bar=False)
                D, I  = self._faiss_idx.search(
                    self._np.array(q_vec, dtype="float32"), top_k * 2  # oversample, filter below
                )
                candidate_descs = [
                    self._faiss_meta[i]
                    for i in I[0]
                    if 0 <= i < len(self._faiss_meta)
                ]
            except Exception:
                candidate_descs = []
        else:
            # Keyword fallback — search all mistakes
            kws = set(query.lower().split())
            candidate_descs = []
            for entries in self._mistakes.values():
                for e in entries:
                    if any(kw in e["description"].lower() for kw in kws):
                        candidate_descs.append(e["description"])

        # Enrich with metadata
        results: list[dict] = []
        desc_set = set()
        for desc in candidate_descs[:top_k]:
            if desc in desc_set:
                continue
            desc_set.add(desc)
            # Find the full entry for metadata
            meta = {"description": desc, "resolved": False, "occurrences": 1, "context": {}}
            for entries in self._mistakes.values():
                for e in entries:
                    if e["description"] == desc:
                        meta["resolved"]    = e.get("context", {}).get("resolved", False)
                        meta["occurrences"] = e.get("occurrences", 1)
                        meta["context"]     = e.get("context", {})
                        break
            results.append(meta)

        return results

    # ── Summary ───────────────────────────────────────────────
    def print_summary(self) -> None:
        print("\n🧠 Agent Memory Summary")
        print("─"*45)
        print(f"  Mistakes:  {sum(len(v) for v in self._mistakes.values())}")
        print(f"  Decisions: {sum(len(v) for v in self._decisions.values())}")
        print(f"  Patterns:  {sum(len(v) for v in self._patterns.values())}")
        print(f"  Vector:    {'FAISS enabled ✅' if self._faiss_idx else 'keyword only'}")
        if self._mistakes:
            print("\n  Recent pitfalls:")
            for key, entries in list(self._mistakes.items())[:5]:
                kt, ag = key.split(":",1)
                print(f"    [{kt}/{ag}] {entries[-1]['description'][:60]}")
        print("─"*45)

    def clear(self, confirm: bool = False) -> None:
        if not confirm: print("Pass confirm=True to clear"); return
        self._mistakes = {}; self._patterns = {}; self._decisions = {}
        for f, d in [(MEMORY_FILE,self._mistakes),(PATTERNS_FILE,self._patterns),
                     (DECISIONS_FILE,self._decisions)]:
            self._save(f, d)
        for p in (FAISS_INDEX, FAISS_META):
            if p.exists(): p.unlink()
        self._faiss_idx  = None
        self._faiss_meta = []
        print("✓ Memory cleared")

    # ── Helpers ───────────────────────────────────────────────
    def _dedupe(self, key: str) -> None:
        merged: dict[str, dict] = {}
        for e in self._mistakes.get(key, []):
            d = _norm(e["description"])
            if d in merged:
                merged[d]["occurrences"] += 1
                merged[d]["timestamp"]    = e["timestamp"]
            else: merged[d] = {**e, "occurrences": e.get("occurrences",1)}
        self._mistakes[key] = list(merged.values())

    @staticmethod
    def _load(p: Path) -> dict:
        try: return json.loads(p.read_text())
        except (FileNotFoundError, json.JSONDecodeError): return {}

    @staticmethod
    def _save(p: Path, d: dict) -> None:
        p.write_text(json.dumps(d, indent=2))


def _now() -> str: return datetime.now(timezone.utc).isoformat()
def _norm(t: str) -> str: return re.sub(r"[^\w\s]","",t.lower()).strip()


if __name__ == "__main__":
    import sys
    mem = AgentMemory()
    if len(sys.argv) > 1 and sys.argv[1] == "clear":
        mem.clear(confirm=True)
    elif len(sys.argv) > 1 and sys.argv[1] == "search":
        query = " ".join(sys.argv[2:]) or "missing index"
        print(f"\nSemantic search: '{query}'")
        for m in mem.recall_mistakes_semantic(query):
            print(f"  • {m}")
    else:
        mem.print_summary()
        for tt in ("story","bug","task"):
            mistakes = mem.recall_mistakes(tt)
            if mistakes:
                print(f"\n  📌 Known pitfalls for '{tt}':")
                for m in mistakes: print(f"    • {m}")
