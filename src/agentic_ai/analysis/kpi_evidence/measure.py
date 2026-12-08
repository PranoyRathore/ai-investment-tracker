"""LLM time-measurement extraction for TEG (KPI flow).

Hybrid search across all of a company's documents, plus every passage matching the KPI's
candidate patterns, finds passages that may report a change in time. The LLM returns one
measurement per process with its exact quote, and judges for each whether the company credits
AI or a digital investment (quoting the words that make the link) and whether the process is
the company's own. Code checks that the quote is in its passage, that every number is in the
quote and that the attribution words are in the text the LLM read. Only measurements passing
all three, credited to AI or digital investment and in the company's own operations, are used;
the rest are kept for auditing.
"""

import logging
import re
from typing import Literal

import psycopg
from pydantic import BaseModel, Field

from agentic_ai.analysis import verify
from agentic_ai.analysis.llm import StructuredLLM
from agentic_ai.analysis.search import QueryEmbedder, locate, multi_search, with_context
from agentic_ai.config import load_prompt
from agentic_ai.database import measurements as mdb
from agentic_ai.database import passages
from agentic_ai.database.passages import Filters

log = logging.getLogger("agentic_ai.analysis")
STAGE = "measure"


class TimeValue(BaseModel):
    value: float | None = None
    low: float | None = None
    high: float | None = None
    unit: str | None = None
    bound: Literal["exact", "more_than", "less_than", "about"] | None = None


class Measurement(BaseModel):
    passage_ref: int
    workflow: str
    # No defaults for the judgments: the LLM must make each one for every measurement.
    what_changed: Literal["time", "volume", "productivity", "outcome"]
    achieved: bool
    time_before: TimeValue | None = None
    time_after: TimeValue | None = None
    published_reduction_pct: float | None = None
    reduction_low: float | None = None
    reduction_high: float | None = None
    reduction_bound: Literal["exact", "more_than", "about", "up_to"] | None = None
    reduction_kind: Literal["less_time", "faster"] | None = None
    time_type: Literal["T", "C", "W", "S"] = "C"
    exact_quote: str
    attribution: Literal["ai", "digital", "not_stated"]
    attribution_evidence: str = ""
    own_process: bool


class MeasureAnswer(BaseModel):
    measurements: list[Measurement] = Field(default_factory=list)


def numbers_of(m: Measurement) -> list[float | None]:
    vals = []
    for t in (m.time_before, m.time_after):
        if t:
            vals += [t.value, t.low, t.high]
    vals += [m.published_reduction_pct, m.reduction_low, m.reduction_high]
    return vals


def _numbers_ok(m: Measurement, quote: str) -> bool:
    """Every number returned must be written in the quote. "in half" counts as 50."""
    return verify.numbers_in_quote(numbers_of(m), quote)


def _prompt(conn, company: str, ticker: str, rows: list[dict], context: int) -> str:
    lines = [f"Company: {company} ({ticker})", ""]
    for i, row in enumerate(rows, 1):
        lines.append(f"### Passage {i} ({row['doc_type']} {row['fiscal_period']}, "
                     f"{row.get('speaker') or row.get('section') or ''})")
        lines.append(with_context(conn, row, context))
        lines.append("")
    return "\n".join(lines)


def candidates(conn, search_cfg: dict, filters: Filters, qe: QueryEmbedder | None, limit: int) -> list[dict]:
    """The concept queries' top passages, then every passage matching the candidate patterns
    that they missed. The patterns only gather candidates; the LLM judges each one."""
    rows = multi_search(conn, search_cfg["concept_queries"], filters, qe, per_query=limit, limit=limit).rows
    seen = {r["id"] for r in rows}
    for row in passages.pattern_matches(conn, search_cfg.get("candidate_patterns") or [], filters):
        if row["id"] not in seen:
            rows.append({**row, "via": "pattern"})
            seen.add(row["id"])
    return rows


def has_numbers(m: Measurement) -> bool:
    """A published percentage, or both a before and an after time."""
    def given(t):
        return t is not None and (t.value is not None or t.low is not None or t.high is not None)
    return (m.published_reduction_pct is not None or m.reduction_low is not None
            or (given(m.time_before) and given(m.time_after)))


def counts(m: Measurement) -> bool:
    """Whether the LLM judged this a time saving TEG counts: an achieved change in time (not
    volume, productivity or a health outcome) with published numbers, credited to AI or
    digital investment, in the company's own operations."""
    return (m.what_changed == "time" and m.achieved and has_numbers(m)
            and m.attribution in ("ai", "digital") and m.own_process)


def attribution_found(conn, m: Measurement, row: dict, context: int, pattern: str | None) -> bool | None:
    """True when the words naming the credited technology do name one (the KPI's
    attribution_pattern) and are in the passage or the context the LLM read; None when the
    LLM credited no technology. Whether that technology caused the change is the LLM's call."""
    if m.attribution == "not_stated":
        return None
    evidence = (m.attribution_evidence or "").strip()
    if not evidence or (pattern and not re.search(pattern, evidence, re.I)):
        return False
    # A technology name can be short ("GenAI", "Agentic AI"), unlike a supporting quote.
    return verify.quote_in_passage(evidence, with_context(conn, row, context), min_chars=4)


FORECAST = re.compile(r"\b(expect\w*|will|aims? to|aiming to|plans? to|planning to|anticipat\w*|intends? to|working toward|on track to|goal (is|of)|projected to|forecast\w*)\b", re.I)
# Not "target": "an area we have targeted for growth" introduces a result.
FIRST_NUMBER = re.compile(r"\d|\bhalf\b", re.I)


def forecast_before_number(quote: str) -> bool:
    """A forecast word before the first number ("is expected to cut time to therapy in half")
    means the figure is a goal, not a result. Words after it ("shortened ... by 26%, and we
    expect this to accelerate") don't change a result already reported."""
    first = FIRST_NUMBER.search(quote)
    return bool(FORECAST.search(quote[: first.start()] if first else quote))


def measure_company(
    conn: psycopg.Connection, kpi: dict, ticker: str, company: str, llm: StructuredLLM,
    qe: QueryEmbedder | None, run_id: int, limit: int = 30, passages_per_call: int = 6, context: int = 1,
) -> dict:
    system = load_prompt("measure.md")
    s = kpi["search"]
    filters = Filters(tickers=[ticker], company_speakers_only=True, include_tables=False)
    rows = candidates(conn, s, filters, qe, limit)
    found = []
    for start in range(0, len(rows), passages_per_call):
        batch = rows[start:start + passages_per_call]
        answer, key, _ = llm(system, _prompt(conn, company, ticker, batch, context))
        for m in answer.measurements:
            if 1 <= m.passage_ref <= len(batch):
                found.append((batch[m.passage_ref - 1], m, key))

    # A reviewed measurement found again is kept with its decision. Unreviewed ones are rebuilt
    # on every run (from cached answers, so for free), so changes to the checks always apply.
    existing = {(r["passage_id"], verify.normalize(r["exact_quote"]), r["workflow"].lower()): r
                for r in mdb.active_for_company(conn, kpi["id"], ticker)
                if r["review_status"] != "unreviewed"}
    keep, inserted, rejected, counted = set(), 0, 0, 0
    with conn.transaction():
        candidate_ids = {r["id"] for r in rows}
        for row, m, key in found:
            located = locate(conn, m.exact_quote, row, context)
            if located is not None and located["id"] != row["id"] and located["id"] in candidate_ids:
                continue  # quoted from a neighbour shown as context; that passage is judged on its own
            target = located or row
            ident = (target["id"], verify.normalize(m.exact_quote), m.workflow.lower())
            if ident in existing:
                keep.add(existing[ident]["id"])
                continue
            numbers_ok = _numbers_ok(m, m.exact_quote)
            attribution_ok = attribution_found(conn, m, row, context, kpi.get("attribution_pattern"))
            tb, ta = m.time_before or TimeValue(), m.time_after or TimeValue()
            new_id = mdb.insert(conn, {
                "kpi_id": kpi["id"], "ticker": ticker, "document_id": row["document_id"],
                "passage_id": target["id"], "fiscal_period": row["fiscal_period"],
                "published_on": row["published_on"], "workflow": m.workflow,
                "before_value": tb.value, "before_low": tb.low, "before_high": tb.high,
                "before_unit": tb.unit, "before_bound": tb.bound, "after_value": ta.value, "after_low": ta.low,
                "after_high": ta.high, "after_unit": ta.unit, "after_bound": ta.bound,
                "reduction_value": m.published_reduction_pct, "reduction_bound": m.reduction_bound,
                "reduction_low": m.reduction_low, "reduction_high": m.reduction_high,
                "reduction_kind": m.reduction_kind
                if m.published_reduction_pct is not None or m.reduction_low is not None else None,
                # The LLM's judgment, overruled when the quote states the figure as a forecast.
                "what_changed": m.what_changed,
                "achieved": m.achieved and not forecast_before_number(m.exact_quote),
                "time_type": m.time_type, "exact_quote": m.exact_quote,
                "attribution": m.attribution, "attribution_evidence": m.attribution_evidence or None,
                "attribution_verified": attribution_ok, "own_process": m.own_process,
                "quote_verified": located is not None, "numbers_verified": numbers_ok,
                "model": llm.model, "prompt_version": llm.prompt_version, "cache_key": key,
                "run_id": run_id,
            })
            existing[ident] = {"id": new_id}
            keep.add(new_id)
            inserted += 1
            rejected += not (located is not None and numbers_ok)
            counted += (counts(m) and not forecast_before_number(m.exact_quote) and located is not None
                        and numbers_ok and bool(attribution_ok))
        stale = [r["id"] for r in mdb.active_for_company(conn, kpi["id"], ticker) if r["id"] not in keep]
        mdb.supersede(conn, stale, run_id)
    return {"ticker": ticker, "passages": len(rows), "inserted": inserted, "failed_checks": rejected,
            "counted": counted,
            "superseded": len(stale)}
