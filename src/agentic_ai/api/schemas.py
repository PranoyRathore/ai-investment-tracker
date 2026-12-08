"""Pydantic request and response models. FastAPI publishes them at /docs."""

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class Model(BaseModel):
    model_config = ConfigDict(from_attributes=True, extra="ignore")


class Company(Model):
    ticker: str
    name: str
    segment: str | None = None
    cik: int | None = None


class Disclosure(Model):
    id: int
    ticker: str
    company: str | None = None
    fiscal_period: str | None = None
    published_on: date | None = None
    doc_type: str | None = None
    document_id: int
    passage_id: str
    exact_quote: str
    speaker_role: str | None = None
    disclosure_type: str
    summary: str | None = None
    initiative_name: str | None = None
    initiative_stage: str | None = None
    initiative_id: int | None = None
    initiative: str | None = None
    link_status: str | None = None
    link_confidence: float | None = None
    business_function: str | None = None
    amount_value: float | None = None
    amount_unit: str | None = None
    amount_text: str | None = None
    period_covered: str | None = None
    scope: str | None = None
    metric_name: str | None = None
    metric_value: float | None = None
    metric_unit: str | None = None
    direction: str | None = None
    is_forward_looking: bool = False
    confidence: float | None = None
    judge_verdict: str | None = None
    judge_problem: str | None = None
    judge_reason: str | None = None
    review_status: str
    duplicate_of_disclosure_id: int | None = None
    source_url: str | None = None


class DisclosurePage(Model):
    items: list[Disclosure]
    total: int
    limit: int
    offset: int


class ContextPassage(Model):
    id: str
    position: int
    text: str
    is_target: bool = False


class Source(Model):
    """Everything the Source panel shows."""
    passage_id: str
    quote: str | None = None
    quote_found: bool = False
    quote_start: int | None = None
    quote_end: int | None = None
    passage_text: str
    context: list[ContextPassage] = []
    ticker: str
    company: str
    doc_type: str | None = None
    fiscal_period: str | None = None
    published_on: date | None = None
    section: str | None = None
    section_title: str | None = None
    speaker: str | None = None
    speaker_role: str | None = None
    call_part: str | None = None
    page: int | None = None
    source: str | None = None
    tier: str
    link: str | None = None
    link_label: str
    stored_copy: str
    document_id: int
    also_in: list[dict] = []


class SearchHit(Model):
    id: str
    document_id: int
    ticker: str
    doc_type: str | None = None
    fiscal_period: str | None = None
    section: str | None = None
    section_title: str | None = None
    speaker: str | None = None
    text: str
    score: float | None = None
    kw_rank: int | None = None
    vec_rank: int | None = None


class SearchResponse(Model):
    query: str
    semantic: bool
    note: str | None = None
    passages: list[SearchHit]
    disclosures: list[Disclosure]


class ReviewDecision(BaseModel):
    target_type: Literal["disclosure", "link", "initiative", "criterion_score", "time_measurement",
                         "target_outcome"]
    target_key: str
    decision: Literal["approved", "edited", "rejected", "merged", "unmerged"]
    edits: dict[str, Any] = Field(default_factory=dict)
    note: str | None = None


class BulkItem(BaseModel):
    target_type: Literal["disclosure", "link", "initiative", "criterion_score", "time_measurement",
                         "target_outcome"]
    target_key: str


class BulkDecision(BaseModel):
    items: list[BulkItem] = Field(min_length=1, max_length=500)
    decision: Literal["approved", "rejected"]
    note: str | None = None


class ReviewResult(Model):
    review_id: int
    target_type: str
    target_key: str
    decision: str


class QueueItem(Model):
    kind: str
    key: str
    ticker: str
    problem: str | None = None
    fiscal_period: str | None = None
    priority: float
    title: str | None = None
    quote: str | None = None
    passage_id: str | None = None
    document_id: int | None = None
    detail: str | None = None


class QueueResponse(Model):
    items: list[QueueItem]
    counts: dict[str, int]
    problems: dict[str, int] = {}


class KpiValue(Model):
    id: int
    kpi_id: str
    ticker: str
    company: str | None = None
    fiscal_period: str
    workflow: str
    status: str
    value: float | None = None
    value_low: float | None = None
    value_high: float | None = None
    bound: str | None = None
    unit: str | None = None
    label: str | None = None
    evidence_grade: str | None = None
    evidence_tier: str | None = None
    reason: str | None = None
    details: dict = {}
    computed_at: datetime | None = None


class IngestionStatus(Model):
    counts: dict[str, int]
    flagged: list[dict]
    passages: int
    embedded: int
    embed_today: int
    recent_runs: list[dict]
