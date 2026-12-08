"""LLM criterion scoring for rubric KPIs such as the Base Score (KPI flow).

For each criterion: hybrid search inside the company's documents (only those for the period
or earlier) finds the likeliest evidence, the LLM scores the criterion from those passages
with supporting quotes, and code checks every quote. Scores go to the review queue; the KPI
calculator does the arithmetic.
"""

import logging
import re

import psycopg
from pydantic import BaseModel, Field, field_validator

from agentic_ai.analysis.llm import StructuredLLM
from agentic_ai.analysis.search import QueryEmbedder, locate, search, with_context
from agentic_ai.config import load_prompt
from agentic_ai.database import assessments
from agentic_ai.database.passages import Filters
from agentic_ai.kpis.definitions import criteria

log = logging.getLogger("agentic_ai.analysis")
STAGE = "assess"


class Quote(BaseModel):
    passage_ref: int
    exact_quote: str


class CriterionAnswer(BaseModel):
    score: float = Field(description="0, 0.5 or 1")
    rationale: str = ""
    quotes: list[Quote] = Field(default_factory=list)

    @field_validator("score")
    @classmethod
    def snap(cls, v: float) -> float:
        return min((0.0, 0.5, 1.0), key=lambda s: abs(s - v))


def evidence_filters(ticker: str, fiscal_period: str, years: int | None = None) -> Filters:
    """Only documents for the period or earlier, so a 2025 score never uses 2026 evidence.
    With `years`, only that many fiscal years up to the period (1 = the period's year only)."""
    year = int(fiscal_period[:4])
    return Filters(tickers=[ticker], period_from=f"{year - years + 1}Q1" if years else None,
                   period_to=f"{year}Q4", company_speakers_only=True, include_tables=False)


def dimension_filters(kpi: dict, dimension: str, ticker: str, fiscal_period: str) -> Filters:
    """The evidence filters for one dimension, using its evidence_years if it sets one (the
    financial dimension looks only at the scored year, since it asks about current results)."""
    years = (kpi.get("dimensions", {}).get(dimension) or {}).get("evidence_years")
    return evidence_filters(ticker, fiscal_period, years)


def criterion_query(spec: dict) -> str:
    query = spec["question"] + (" " + spec["full"] if spec.get("full") else "")
    for term in spec.get("terms") or []:
        query += f" {term}"
    return query


def _words(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.lower()))


def drop_repeats(rows: list[dict], limit: int, overlap: float = 0.7) -> list[dict]:
    """Keep one copy of passages that filings repeat year after year (the same risk factor or
    regulation paragraph in every 10-K), so repeats don't fill the evidence slots. Two passages
    from different documents are repeats when most of the shorter one's words are in the other
    (chunk boundaries shift between years). The copy kept is the newest, in the place of the
    best-ranked one."""
    kept: list[tuple[dict, set[str]]] = []
    for row in rows:
        words = _words(row["text"])
        for i, (other, other_words) in enumerate(kept):
            if row.get("document_id") == other.get("document_id"):
                continue
            if len(words & other_words) / max(1, min(len(words), len(other_words))) >= overlap:
                if (row.get("fiscal_period") or "") > (other.get("fiscal_period") or ""):
                    kept[i] = (row, words)
                break
        else:
            kept.append((row, words))
            if len(kept) == limit:
                break
    return [row for row, _ in kept]


def evidence_rows(conn, spec: dict, filters: Filters, qe: QueryEmbedder | None, limit: int) -> list[dict]:
    """The passages a criterion is scored from (the second check reads the same ones)."""
    rows = search(conn, criterion_query(spec), filters, qe, limit=limit * 4).rows
    return drop_repeats(rows, limit)


def _prompt(conn, company: str, ticker: str, period: str, crit: dict, rows: list[dict], context: int) -> str:
    lines = [f"Company: {company} ({ticker}), fiscal year {period}",
             f"Criterion: {crit['question']}",
             f"Full score (1): {crit.get('full', 'clear, specific evidence that the answer is yes')}",
             f"Partial score (0.5): {crit.get('partial', 'some evidence, but general or limited')}",
             ""]
    for i, row in enumerate(rows, 1):
        lines.append(f"### Passage {i} ({row['doc_type']} {row['fiscal_period']}, "
                     f"{row.get('speaker') or row.get('section') or ''})")
        lines.append(with_context(conn, row, context))
        lines.append("")
    return "\n".join(lines)


def assess_company(
    conn: psycopg.Connection, kpi: dict, ticker: str, company: str, fiscal_period: str,
    llm: StructuredLLM, qe: QueryEmbedder | None, run_id: int, per_criterion: int = 8, context: int = 1,
    only: list[str] | None = None,
) -> dict:
    system = load_prompt("assess.md")
    stats = {"criteria": 0, "written": 0, "unchanged": 0, "unverified": 0, "no_evidence": 0}
    with conn.transaction():
        stats["retired"] = assessments.retire_removed(
            conn, kpi["id"], ticker, fiscal_period, [c for _, c, _ in criteria(kpi)], run_id)
    for dimension, criterion, spec in criteria(kpi):
        if only and criterion not in only:
            continue
        stats["criteria"] += 1
        rows = evidence_rows(conn, spec, dimension_filters(kpi, dimension, ticker, fiscal_period), qe, per_criterion)
        if rows:
            answer, key, _ = llm(system, _prompt(conn, company, ticker, fiscal_period, spec, rows, context))
        else:
            answer, key = CriterionAnswer(score=0, rationale="No documents were found to search."), None
        current = assessments.active_one(conn, kpi["id"], ticker, fiscal_period, criterion)
        if current and key and current["cache_key"] == key:
            stats["unchanged"] += 1
            continue
        evidence = []
        for q in answer.quotes:
            if not 1 <= q.passage_ref <= len(rows):
                continue
            row = rows[q.passage_ref - 1]
            located = locate(conn, q.exact_quote, row, context)
            target = located or row
            evidence.append({"passage_id": target["id"], "document_id": row["document_id"],
                             "exact_quote": q.exact_quote, "quote_verified": located is not None})
        verified = [e for e in evidence if e["quote_verified"]]
        evidence_ok = (answer.score == 0) or (bool(verified) and len(verified) == len(evidence))
        no_evidence = answer.score == 0 and not evidence
        with conn.transaction():
            assessments.save_score(conn, {
                "kpi_id": kpi["id"], "ticker": ticker, "fiscal_period": fiscal_period,
                "dimension": dimension, "criterion": criterion, "score": answer.score,
                "rationale": answer.rationale, "no_evidence": no_evidence,
                "evidence_verified": evidence_ok, "model": llm.model,
                "prompt_version": llm.prompt_version, "cache_key": key,
            }, evidence, run_id)
        stats["written"] += 1
        stats["unverified"] += not evidence_ok
        stats["no_evidence"] += no_evidence
    return {"ticker": ticker, "fiscal_period": fiscal_period, **stats}
