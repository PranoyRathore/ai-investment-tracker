"""LLM disclosure extraction (disclosure flow, stages 5-7: find, extract, verify).

For each document: hybrid search picks the passages worth reading, the LLM reads them in
small batches with nearby context and returns structured disclosures, and code checks that
every quote appears in its passage. A disclosure whose quote fails is kept for auditing but
hidden from every page (`visible_disclosures`).
"""

import hashlib
import json
import logging
from typing import Literal

import psycopg
from pydantic import BaseModel, Field, field_validator

from agentic_ai.analysis import verify
from agentic_ai.analysis.disclosures import boilerplate, scope
from agentic_ai.analysis.llm import StructuredLLM
from agentic_ai.analysis.search import QueryEmbedder, locate, multi_search, with_context
from agentic_ai.config import ROOT, load_prompt
from agentic_ai.database import disclosures as db
from agentic_ai.database import passages, runs
from agentic_ai.database.passages import Filters
from agentic_ai.ingestion.segment import section_title

log = logging.getLogger("agentic_ai.analysis")
STAGE = "extract"

DisclosureType = Literal["investment", "deployment", "outcome", "target", "strategy", "risk_boilerplate"]
Stage = Literal["announced", "pilot", "rollout", "scaled", "outcome_reported", "paused_or_ended"]
Scope = Literal["ai_specific", "ai_and_digital", "broad_technology"]


class ExtractedDisclosure(BaseModel):
    passage_ref: int = Field(description="Number of the passage the quote comes from")
    exact_quote: str = Field(description="One or two sentences copied exactly from the passage")
    disclosure_type: DisclosureType
    summary: str
    initiative_name: str | None = None
    initiative_stage: Stage | None = None
    business_function: str | None = None
    amount_value: float | None = None
    amount_unit: str | None = None
    amount_text: str | None = None
    period_covered: str | None = None
    scope: Scope = "ai_specific"
    metric_name: str | None = None
    metric_value: float | None = None
    metric_unit: str | None = None
    direction: Literal["increase", "decrease", "flat"] | None = None
    is_forward_looking: bool = False
    confidence: float = Field(default=0.5, ge=0, le=1)

    @field_validator("initiative_name", "initiative_stage", "business_function", "amount_unit", "amount_text",
                     "period_covered", "metric_name", "metric_unit", "direction", mode="before")
    @classmethod
    def empty_is_none(cls, v):
        """Models sometimes write "null" or "none" as text for a missing value; store nothing."""
        if isinstance(v, str) and v.strip().lower() in EMPTY_WORDS:
            return None
        return v


EMPTY_WORDS = {"", "null", "none", "n/a", "na", "not stated", "not specified", "unknown"}


class ExtractionAnswer(BaseModel):
    disclosures: list[ExtractedDisclosure] = Field(default_factory=list)


def load_lexicon() -> dict:
    import yaml

    lexicon = yaml.safe_load((ROOT / "configs" / "ai_lexicon.yaml").read_text(encoding="utf-8"))
    learned = ROOT / "configs" / "ai_lexicon.learned.yaml"
    if learned.exists():
        extra = yaml.safe_load(learned.read_text(encoding="utf-8")) or {}
        lexicon["terms"] = list(dict.fromkeys([*lexicon["terms"], *(extra.get("terms") or [])]))
    return lexicon


def version_key(stage_cfg: dict, lexicon: dict) -> str:
    payload = json.dumps([stage_cfg["model"], stage_cfg["prompt_version"], lexicon], sort_keys=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:24]


def candidates(conn: psycopg.Connection, document_id: int, lexicon: dict, qe: QueryEmbedder | None) -> list[dict]:
    """The passages of one document worth sending to the LLM."""
    s = lexicon.get("search", {})
    filters = Filters(document_ids=[document_id], company_speakers_only=True, include_tables=False)
    result = multi_search(
        conn, lexicon["concept_queries"], filters, qe,
        per_query=s.get("passages_per_document", 12), limit=s.get("passages_per_document", 12),
        terms=lexicon["terms"], term_limit=s.get("term_matches_per_document", 40),
    )
    # Boilerplate found by code rules (risk factors, disclaimers, ...) isn't worth an LLM call.
    rows = [r for r in result.rows if boilerplate.classify(conn, r) is None]
    return sorted(rows, key=lambda r: r["position"])


def _batch_prompt(conn: psycopg.Connection, doc: dict, company: str, batch: list[dict], context: int) -> str:
    header = (f"Company: {company} ({doc['ticker']})\nDocument: {doc['doc_type']}, fiscal period "
              f"{doc['fiscal_period'] or 'unknown'}\n")
    blocks = []
    for i, row in enumerate(batch, 1):
        where = row.get("speaker") or section_title(row.get("section"), doc["doc_type"])
        blocks.append(f"### Passage {i} ({where})\n{with_context(conn, row, context)}")
    return header + "\n\n" + "\n\n".join(blocks)


def extract_document(
    conn: psycopg.Connection, doc: dict, company: str, llm: StructuredLLM, lexicon: dict,
    qe: QueryEmbedder | None, run_id: int, vkey: str, passages_per_call: int = 6,
) -> dict:
    """Extract one document. Rows reproduced from an earlier run (same passage and quote)
    are kept with their review decisions and links; rows no longer produced are superseded."""
    context = lexicon.get("search", {}).get("context_passages", 1)
    rows = candidates(conn, doc["id"], lexicon, qe)
    system = load_prompt("extract.md")
    found: list[tuple[dict, ExtractedDisclosure]] = []
    for start in range(0, len(rows), passages_per_call):
        batch = rows[start:start + passages_per_call]
        answer, _, _ = llm(system, _batch_prompt(conn, doc, company, batch, context))
        for item in answer.disclosures:
            if 1 <= item.passage_ref <= len(batch):
                found.append((batch[item.passage_ref - 1], item))

    # A reviewed row is kept when its quote is found again, so the decision and links survive.
    # An unreviewed row from an older model or prompt is replaced, so the new type, summary
    # and fields reach pages instead of the old ones.
    existing = {(d["passage_id"], verify.normalize(d["exact_quote"])): d
                for d in db.active_for_document(conn, doc["id"])
                if d["review_status"] != "unreviewed"
                or (d["model"], d["prompt_version"]) == (llm.model, llm.prompt_version)}
    keep, inserted, failed = set(), 0, 0
    with conn.transaction():
        for row, item in found:
            located = locate(conn, item.exact_quote, row, context)
            target = located or row
            key = (target["id"], verify.normalize(item.exact_quote))
            if key in existing:
                keep.add(existing[key]["id"])
                continue
            fields = item.model_dump(exclude={"passage_ref"})
            fields["scope"] = scope.classify(item.exact_quote)   # a word rule, so code decides it
            fields.update(
                document_id=doc["id"], passage_id=target["id"],
                passage_text_hash=passages.text_hash(target["text"]), run_id=run_id,
                ticker=doc["ticker"], fiscal_period=doc["fiscal_period"],
                published_on=doc["published_on"], speaker_role=target.get("speaker_role"),
                quote_verified=located is not None, model=llm.model,
                prompt_version=llm.prompt_version,
            )
            new_id = db.insert(conn, fields)
            existing[key] = {"id": new_id}
            keep.add(new_id)
            inserted += 1
            failed += located is None
        stale = [d["id"] for d in db.active_for_document(conn, doc["id"]) if d["id"] not in keep]
        db.supersede(conn, stale, run_id)
        runs.mark_stage_done(conn, doc["id"], STAGE, vkey, run_id)
    return {"candidates": len(rows), "inserted": inserted, "quote_failed": failed,
            "superseded": len(stale)}
