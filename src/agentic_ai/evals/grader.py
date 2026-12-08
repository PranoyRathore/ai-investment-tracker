"""Free-text grading (LLM as a grader). The quote check already proves every quote is in its
source; the free text written around quotes (disclosure summaries, criterion rationales) has
no such check. A grader from a different model family reads each one with its source and
says whether it is supported. Items it flags are listed for a person to spot-check, which is
also how to tell whether the grader itself can be trusted.
"""

from typing import Literal

import psycopg
from pydantic import BaseModel, Field

from agentic_ai.analysis.kpi_evidence.assess import dimension_filters, evidence_rows
from agentic_ai.analysis.llm import StructuredLLM
from agentic_ai.analysis.search import QueryEmbedder
from agentic_ai.config import company_details, load_config, load_prompt
from agentic_ai.database import assessments, runs
from agentic_ai.evals import metrics
from agentic_ai.kpis import definitions

PASSAGE_CHARS = 1500


class Grade(BaseModel):
    verdict: Literal["supported", "partly", "unsupported"]
    unsupported_claims: list[str] = Field(default_factory=list)
    reason: str = ""


def _summarize(grades: list[tuple[str, Grade]]) -> dict:
    n = len(grades)
    flagged = [f"[{g.verdict}] {label} | {'; '.join(g.unsupported_claims) or g.reason}"
               for label, g in grades if g.verdict != "supported"]
    return {"supported": metrics.rate(sum(g.verdict == "supported" for _, g in grades), n),
            "unsupported": metrics.rate(sum(g.verdict == "unsupported" for _, g in grades), n),
            "flagged_for_spot_check": flagged}


def _grader(conn: psycopg.Connection) -> tuple[StructuredLLM, str, int]:
    cfg = load_config("extraction")["stages"]["grade"]
    run_id = runs.start_run(conn, "eval-grade", cfg["model"], cfg["prompt_version"])
    return StructuredLLM(conn, "grade", cfg, Grade, run_id), load_prompt("grade.md"), run_id


def summaries(eval_conn: psycopg.Connection, limit: int = 40) -> dict:
    """Disclosure summaries from the eval run, against their quotes."""
    llm, system, run_id = _grader(eval_conn)
    names = {t: d["name"] for t, d in company_details().items()}
    rows = eval_conn.execute(
        "SELECT id, ticker, exact_quote, summary FROM disclosures WHERE superseded_by_run_id IS NULL "
        "AND quote_verified AND disclosure_type <> 'risk_boilerplate' AND summary IS NOT NULL "
        "ORDER BY id LIMIT %s", (limit,)).fetchall()
    grades = []
    for r in rows:
        company = names.get(r["ticker"], r["ticker"])
        prompt = (f"Source (quote from a {company} ({r['ticker']}) document):\n{r['exact_quote']}\n\n"
                  f"Text to check (summary of the quote):\n{r['summary']}")
        g, _, _ = llm(system, prompt)
        grades.append((f"#{r['id']} “{r['summary'][:100]}”", g))
    runs.finish_run(eval_conn, run_id)
    eval_conn.commit()
    return {**_summarize(grades), "items": len(rows)}


def rationales(main_conn: psycopg.Connection, eval_conn: psycopg.Connection, qe: QueryEmbedder) -> dict:
    """Criterion-score rationales in the real database (read only), against what the scorer
    read: its quotes and the same passages it was given (the search is rerun, which is
    deterministic). The grader's answers are cached in the eval database."""
    llm, system, run_id = _grader(eval_conn)
    names = {t: d["name"] for t, d in company_details().items()}
    per = load_config("extraction")["stages"]["assess"].get("passages_per_criterion", 8)
    scores = [s for s in assessments.list_scores(main_conn) if s["rationale"]]
    evidence: dict[int, list] = {}
    for e in assessments.evidence_for(main_conn, [s["id"] for s in scores]) if scores else []:
        evidence.setdefault(e["criterion_score_id"], []).append(e)
    specs: dict[str, dict] = {}
    kpis: dict[str, dict] = {}
    grades = []
    for s in scores:
        if s["kpi_id"] not in specs:
            kpis[s["kpi_id"]] = definitions.load(s["kpi_id"])
            specs[s["kpi_id"]] = {c: spec for _, c, spec in definitions.criteria(kpis[s["kpi_id"]])}
        spec = specs[s["kpi_id"]].get(s["criterion"])
        filters = dimension_filters(kpis[s["kpi_id"]], s["dimension"], s["ticker"], s["fiscal_period"])
        rows = evidence_rows(main_conn, spec, filters, qe, per) if spec else []
        quotes = "\n".join(f"- {e['exact_quote']}" for e in evidence.get(s["id"], [])) or "(no quotes)"
        passages = "\n\n".join(f"[{i}] {r['text'][:PASSAGE_CHARS]}" for i, r in enumerate(rows, 1)) or "(none)"
        criterion = spec["question"] if spec else s["criterion"]
        prompt = (f"Source for a score of {s['score']:g} given to {names.get(s['ticker'], s['ticker'])} "
                  f"({s['ticker']}) on the criterion: {criterion}\n\n"
                  f"Quotes the scorer cited:\n{quotes}\n\nPassages the scorer read:\n{passages}\n\n"
                  f"Text to check (the score's rationale):\n{s['rationale']}")
        g, _, _ = llm(system, prompt)
        grades.append((f"{s['ticker']} {s['criterion']} = {s['score']:g}", g))
    main_conn.commit()
    runs.finish_run(eval_conn, run_id)
    eval_conn.commit()
    return {**_summarize(grades), "items": len(scores)}
