"""Second check on extracted disclosures (LLM as a judge).

A different model from the one that extracted reads each disclosure with its passage and
decides keep or drop. The prompt also carries the reviewer's past decisions on the most
similar quotes (found by embedding similarity), so the judge follows how the reviewer
draws the line. Items where the judge agrees with the extraction need less human review;
disagreements go to the review queue.
"""

import logging
from dataclasses import dataclass
from typing import Literal

import numpy as np
import psycopg
from pydantic import BaseModel, Field

from agentic_ai.analysis.llm import StructuredLLM
from agentic_ai.analysis.search import with_context
from agentic_ai.config import load_prompt
from agentic_ai.database import documents, passages
from agentic_ai.ingestion.segment import section_title

log = logging.getLogger("agentic_ai.analysis")
STAGE = "judge"

Problem = Literal["none", "no_technology", "boilerplate", "sales_result", "not_company", "passing_mention"]


class JudgeVerdict(BaseModel):
    verdict: Literal["keep", "drop"]
    problem: Problem = "none"
    reason: str = ""
    confidence: float = Field(default=0.5, ge=0, le=1)


@dataclass
class Precedent:
    """A disclosure the reviewer already decided."""
    id: int
    quote: str
    decision: str          # "kept" or "rejected"
    note: str = ""
    vector: np.ndarray | None = None


def decided_precedents(conn: psycopg.Connection) -> list[Precedent]:
    """Every disclosure a reviewer approved, edited or rejected, with the latest note."""
    rows = conn.execute(
        """
        SELECT d.id, d.exact_quote, d.review_status,
               (SELECT r.note FROM reviews r WHERE r.target_type = 'disclosure'
                  AND r.target_key = d.id::text ORDER BY r.id DESC LIMIT 1) AS note
        FROM disclosures d
        WHERE d.review_status IN ('approved', 'edited', 'rejected')
        """
    ).fetchall()
    return [Precedent(r["id"], r["exact_quote"],
                      "rejected" if r["review_status"] == "rejected" else "kept", r["note"] or "")
            for r in rows]


def embed_precedents(items: list[Precedent], embedder) -> None:
    missing = [p for p in items if p.vector is None]
    if missing:
        vectors = embedder.embed_documents([("", p.quote) for p in missing])
        for p, v in zip(missing, vectors):
            p.vector = v


def nearest(items: list[Precedent], vector: np.ndarray, k: int, exclude: set[int] = frozenset(),
            min_similarity: float = 0.0, decision: str | None = None) -> list[tuple[float, Precedent]]:
    """The k most similar decided quotes (vectors are normalized, so dot = cosine),
    optionally only those with one decision."""
    scored = [(float(np.dot(vector, p.vector)), p) for p in items
              if p.id not in exclude and p.vector is not None
              and (decision is None or p.decision == decision)]
    scored = [s for s in scored if s[0] >= min_similarity]
    return sorted(scored, key=lambda s: -s[0])[:k]


def balanced_examples(items: list[Precedent], vector: np.ndarray, kept: int, rejected: int,
                      exclude: set[int] = frozenset(), min_similarity: float = 0.0
                      ) -> list[tuple[float, Precedent]]:
    """The closest kept and the closest rejected quotes, so the judge sees both sides of the
    line. Weak matches (below min_similarity) only share a topic and are left out."""
    picked = (nearest(items, vector, kept, exclude, min_similarity, "kept")
              + nearest(items, vector, rejected, exclude, min_similarity, "rejected"))
    return sorted(picked, key=lambda s: -s[0])


def build_prompt(conn: psycopg.Connection, d: dict, company: str,
                 examples: list[tuple[float, Precedent]], context: int = 1) -> str:
    doc = documents.get(conn, d["document_id"])
    p = passages.get(conn, d["passage_id"])
    lines = [
        f"Company: {company} ({d['ticker']})",
        f"Document: {doc['doc_type']}, fiscal period {doc['fiscal_period'] or 'unknown'}",
        f"Section: {p.get('speaker') or section_title(p.get('section'), doc['doc_type']) or 'unknown'}",
        "",
        # The extractor's labels and summary are left out, so the judge decides on its own.
        f"Quote: {d['exact_quote']}",
        "",
        "Passage the quote came from:",
        with_context(conn, p, context),
    ]
    if examples:
        lines += ["", "Past reviewer decisions on similar quotes:"]
        for _, ex in examples:
            note = f" (reviewer note: {ex.note})" if ex.note else ""
            lines.append(f"- {ex.decision.upper()}: \"{ex.quote}\"{note}")
    return "\n".join(lines)


class Judge:
    def __init__(self, conn: psycopg.Connection, stage_cfg: dict, run_id: int, embedder=None,
                 precedents: list[Precedent] | None = None, invoke=None):
        self.conn, self.cfg, self.embedder = conn, stage_cfg, embedder
        self.llm = StructuredLLM(conn, STAGE, stage_cfg, JudgeVerdict, run_id, invoke=invoke)
        self.system = load_prompt("judge.md")
        self.precedents = decided_precedents(conn) if precedents is None else precedents
        if embedder is not None:
            embed_precedents(self.precedents, embedder)

    def examples_for(self, d: dict) -> list[tuple[float, Precedent]]:
        kept, rejected = self.cfg.get("kept_examples", 3), self.cfg.get("rejected_examples", 2)
        if not (kept or rejected) or self.embedder is None or not self.precedents:
            return []
        vec = self.embedder.embed_documents([("", d["exact_quote"])])[0]
        return balanced_examples(self.precedents, vec, kept, rejected, exclude={d["id"]},
                                 min_similarity=self.cfg.get("example_min_similarity", 0.8))

    def __call__(self, d: dict, company: str) -> JudgeVerdict:
        prompt = build_prompt(self.conn, d, company, self.examples_for(d))
        answer, _, _ = self.llm(self.system, prompt)
        return answer


def reuse_decision(conn: psycopg.Connection, d: dict, model: str, prompt_version: str,
                   cfg: dict | None = None) -> str | None:
    """Copy an earlier decision on the identical quote (same company), so repeated filing text
    is decided once. A reviewer's decision wins over the judge's. Returns "review", "judge" or
    None when there is nothing to copy."""
    from agentic_ai.database import disclosures as ddb
    from agentic_ai.database import reviews

    cfg = cfg or {}
    if cfg.get("copy_reviews", True):
        src = ddb.reviewed_copy(conn, d)
        if src is not None:
            decision = "rejected" if src["review_status"] == "rejected" else "approved"
            before = ddb.apply_review(conn, d["id"], decision, None)
            ddb.mark_copied(conn, d["id"], src["id"])
            reviews.record(conn, "disclosure", d["id"], decision, before, ddb.get(conn, d["id"]),
                           f"Applied automatically: same text as disclosure #{src['id']}")
            return "review"
    if cfg.get("copy_judge", True):
        src = ddb.judged_copy(conn, d, model, prompt_version)
        if src is not None:
            ddb.set_judgment(conn, d["id"], {
                "verdict": src["judge_verdict"], "problem": src["judge_problem"],
                "reason": f"Same text as disclosure #{src['id']}. {src['judge_reason'] or ''}".strip(),
                "confidence": src["judge_confidence"]}, model, prompt_version)
            ddb.mark_copied(conn, d["id"], src["id"])
            return "judge"
    return None
