"""Loading and checking the answer set (evals/answer_set.yaml) and hard cases
(evals/hard_cases.yaml)."""

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from agentic_ai.config import ROOT

ANSWER_SET = ROOT / "evals" / "answer_set.yaml"
HARD_CASES = ROOT / "evals" / "hard_cases.yaml"
TYPES = {"investment", "deployment", "outcome", "target", "strategy", "risk_boilerplate"}
SCOPES = {"ai_specific", "ai_and_digital", "broad_technology"}
TIME_TYPES = {"T", "C", "W", "S"}


class AnswerSetError(ValueError):
    pass


@dataclass
class LabeledDocument:
    raw_path: str
    status: str
    label_disclosures: bool
    disclosures: list[dict] = field(default_factory=list)
    time_measurements: list[dict] = field(default_factory=list)

    @property
    def ticker(self) -> str:
        return Path(self.raw_path).parts[1].upper()

    def required(self) -> list[dict]:
        return [d for d in self.disclosures if not d.get("optional")]


@dataclass
class AnswerSet:
    documents: list[LabeledDocument]
    criteria: list[dict]
    queries: list[dict]

    @property
    def tickers(self) -> list[str]:
        return sorted({d.ticker for d in self.documents} | {q["ticker"] for q in self.queries if q.get("ticker")})

    def status_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for d in self.documents:
            counts[d.status] = counts.get(d.status, 0) + 1
        return counts


def load(path: Path = ANSWER_SET) -> AnswerSet:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    docs, problems = [], []
    for n, d in enumerate(data.get("documents") or [], 1):
        where = f"document {n} ({d.get('raw_path', '?')})"
        if not d.get("raw_path"):
            problems.append(f"{where}: missing raw_path")
            continue
        for k, item in enumerate(d.get("disclosures") or [], 1):
            if not item.get("quote"):
                problems.append(f"{where}, disclosure {k}: missing quote")
            if item.get("type") not in TYPES:
                problems.append(f"{where}, disclosure {k}: type must be one of {sorted(TYPES)}")
            if item.get("scope") and item["scope"] not in SCOPES:
                problems.append(f"{where}, disclosure {k}: scope must be one of {sorted(SCOPES)}")
        for k, m in enumerate(d.get("time_measurements") or [], 1):
            if not m.get("quote"):
                problems.append(f"{where}, time measurement {k}: missing quote")
            if m.get("time_type") not in TIME_TYPES:
                problems.append(f"{where}, time measurement {k}: time_type must be one of {sorted(TIME_TYPES)}")
        docs.append(LabeledDocument(d["raw_path"], d.get("status", "draft"), d.get("label_disclosures", True),
                                    d.get("disclosures") or [], d.get("time_measurements") or []))
    for n, q in enumerate(data.get("queries") or [], 1):
        if not q.get("query") or not q.get("relevant"):
            problems.append(f"query {n}: needs query and relevant")
    if problems:
        raise AnswerSetError("The answer set has problems:\n- " + "\n- ".join(problems))
    return AnswerSet(docs, data.get("criteria") or [], data.get("queries") or [])


def load_hard_cases(path: Path = HARD_CASES) -> list[dict]:
    cases = (yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}).get("cases") or []
    for c in cases:
        if c.get("expect") not in ("keep", "drop") or not c.get("passage_id") or not c.get("quote"):
            raise AnswerSetError(f"Hard case {c.get('id', '?')} needs passage_id, quote and expect: keep|drop")
    return cases
