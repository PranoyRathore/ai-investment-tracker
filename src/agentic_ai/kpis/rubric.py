"""Rubric KPI arithmetic (Base Score). The LLM never does any of this.

A dimension's score is its criteria total divided by 5, times 100 (points_to_100 = 20 per
point). The KPI value is the weighted sum of the dimension scores.
"""

from agentic_ai.database.assessments import effective_score
from agentic_ai.kpis.definitions import criteria, weights_for


def compute(kpi: dict, ticker: str, fiscal_period: str, scores: list[dict],
            document_kinds: dict[str, int] | None = None) -> dict:
    by_criterion = {s["criterion"]: s for s in scores}
    expected = criteria(kpi)
    missing = [c for _, c, _ in expected if c not in by_criterion]
    details = {"document_kinds": document_kinds or {}}
    if missing:
        return {"fiscal_period": fiscal_period, "status": "not_computable",
                "reason": f"missing criterion scores: {len(missing)} of {len(expected)} not assessed",
                "evidence_tier": kpi.get("evidence_tier"), "unit": kpi.get("unit"),
                "details": {**details, "missing": missing}, "inputs": []}
    points = kpi.get("points_to_100", 20)
    weights = weights_for(kpi, ticker)
    totals: dict[str, float] = {d: 0.0 for d in kpi["dimensions"]}
    criteria_out, inputs = {}, []
    zero_no_evidence = unreviewed = unverified = 0
    for dimension, criterion, _ in expected:
        row = by_criterion[criterion]
        value, note = effective_score(row)
        totals[dimension] += value
        zero_no_evidence += bool(row["no_evidence"]) and value == 0
        unreviewed += row["review_status"] == "unreviewed"
        unverified += note == "quote check failed"
        criteria_out[criterion] = {"dimension": dimension, "score": value, "note": note,
                                   "criterion_score_id": row["id"]}
        inputs.append({"input_name": f"{dimension}.{criterion}", "input_value": value,
                       "criterion_score_id": row["id"]})
    dimension_scores = {d: round(total * points, 2) for d, total in totals.items()}
    value = round(sum(dimension_scores[d] * weights[d] for d in dimension_scores), 2)
    return {
        "fiscal_period": fiscal_period, "status": "computed", "value": value, "unit": kpi.get("unit"),
        "evidence_tier": kpi.get("evidence_tier"),
        "details": {**details, "dimensions": dimension_scores, "weights": weights,
                    "criteria": criteria_out, "zero_for_lack_of_evidence": zero_no_evidence,
                    "unreviewed": unreviewed, "quote_check_failed": unverified},
        "inputs": inputs,
    }
