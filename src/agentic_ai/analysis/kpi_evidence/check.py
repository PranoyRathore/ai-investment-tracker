"""Second check on criterion scores (KPI flow, after assess).

A separate LLM call re-reads the passages a score was based on, with the score, its rationale
and quotes, and agrees or suggests another score. Scores it agrees with (and whose quotes
passed the quote check) need no review; disagreements go to the review queue with the
suggested score. The KPI keeps using the original score until a reviewer decides.
"""

import logging
from typing import Literal

import psycopg
from pydantic import BaseModel, field_validator

from agentic_ai.analysis.kpi_evidence.assess import dimension_filters, evidence_rows
from agentic_ai.analysis.llm import StructuredLLM
from agentic_ai.analysis.search import QueryEmbedder, with_context
from agentic_ai.config import load_prompt
from agentic_ai.database import assessments
from agentic_ai.kpis.definitions import criteria

log = logging.getLogger("agentic_ai.analysis")
STAGE = "check"


class CheckAnswer(BaseModel):
    verdict: Literal["agree", "disagree"]
    score: float
    reason: str = ""

    @field_validator("score")
    @classmethod
    def snap(cls, v: float) -> float:
        return min((0.0, 0.5, 1.0), key=lambda s: abs(s - v))


def _prompt(conn, company: str, row: dict, spec: dict, evidence: list[dict], passages: list[dict],
            context: int) -> str:
    lines = [f"Company: {company} ({row['ticker']}), fiscal year {row['fiscal_period']}",
             f"Criterion: {spec['question']}",
             f"Full score (1): {spec.get('full', 'clear, specific evidence that the answer is yes')}",
             f"Partial score (0.5): {spec.get('partial', 'some evidence, but general or limited')}",
             "",
             f"Score given: {row['score']:g}",
             f"Rationale given: {row['rationale'] or ''}"]
    if evidence:
        lines.append("Quotes given:")
        for e in evidence:
            lines.append(f"- \"{e['exact_quote']}\"" + ("" if e["quote_verified"] else " (failed check)"))
    else:
        lines.append("Quotes given: none")
    lines.append("")
    for i, p in enumerate(passages, 1):
        lines.append(f"### Passage {i} ({p['doc_type']} {p['fiscal_period']}, {p.get('speaker') or p.get('section') or ''})")
        lines.append(with_context(conn, p, context))
        lines.append("")
    return "\n".join(lines)


def check_company(conn: psycopg.Connection, kpi: dict, ticker: str, company: str, fiscal_period: str,
                  llm: StructuredLLM, qe: QueryEmbedder | None, per_criterion: int = 8,
                  context: int = 1) -> dict:
    system = load_prompt("check_criterion.md")
    specs = {criterion: spec for _, criterion, spec in criteria(kpi)}
    stats = {"checked": 0, "agree": 0, "disagree": 0, "skipped": 0}
    for row in assessments.active(conn, kpi["id"], ticker, fiscal_period):
        spec = specs.get(row["criterion"])
        # Unreviewed scores are checked on every run: answers are cached, so this is free and
        # changes to how a verdict is read always apply.
        if spec is None or row["review_status"] != "unreviewed":
            stats["skipped"] += 1
            continue
        rows = evidence_rows(conn, spec, dimension_filters(kpi, row["dimension"], ticker, fiscal_period),
                             qe, per_criterion)
        evidence = [dict(e) for e in assessments.evidence_for(conn, [row["id"]])]
        if not rows and not evidence:
            answer = CheckAnswer(verdict="agree", score=0, reason="No documents were found to search.")
        else:
            answer, _, _ = llm(system, _prompt(conn, company, row, spec, evidence, rows, context))
        # A disagreement needs both the verdict and another score. A verdict of agree with a
        # different number (the reason then says the score is correct) is agreement, and so is
        # disagree with the same number, since no other score was suggested.
        disagrees = answer.verdict == "disagree" and answer.score != float(row["score"])
        verdict = "disagree" if disagrees else "agree"
        suggested = answer.score if disagrees else float(row["score"])
        assessments.set_check(conn, row["id"], verdict, suggested, answer.reason, llm.model, llm.prompt_version)
        conn.commit()
        stats["checked"] += 1
        stats[verdict] += 1
    return {"ticker": ticker, "fiscal_period": fiscal_period, **stats}
