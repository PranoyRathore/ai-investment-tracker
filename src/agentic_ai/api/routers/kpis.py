"""KPI definitions, values, the coverage grid and lineage; assessments and TEG measurements."""

import psycopg
from fastapi import APIRouter, Depends, HTTPException

from agentic_ai.api import services
from agentic_ai.api.deps import get_conn
from agentic_ai.database import assessments, measurements

router = APIRouter(prefix="/api", tags=["kpis"])


@router.get("/kpis")
def list_kpis(conn: psycopg.Connection = Depends(get_conn)) -> dict:
    """Every KPI definition (from configs/kpis/) and the company x KPI coverage grid."""
    return services.kpi_list(conn)


@router.get("/kpis/{kpi_id}")
def get_kpi(kpi_id: str, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    try:
        return services.kpi_detail(conn, kpi_id)
    except KeyError as e:
        raise HTTPException(404, str(e)) from e


@router.get("/kpi-values/{value_id}/lineage")
def kpi_lineage(value_id: int, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    data = services.lineage(conn, value_id)
    if data is None:
        raise HTTPException(404, f"No KPI value {value_id}")
    return data


@router.get("/assessments")
def list_assessments(kpi_id: str | None = None, ticker: str | None = None, fiscal_period: str | None = None,
                     conn: psycopg.Connection = Depends(get_conn)) -> list[dict]:
    scores = [dict(s) for s in assessments.list_scores(conn, kpi_id, ticker and ticker.upper(), fiscal_period)]
    evidence = assessments.evidence_for(conn, [s["id"] for s in scores]) if scores else []
    by_score: dict[int, list] = {}
    for e in evidence:
        by_score.setdefault(e["criterion_score_id"], []).append(dict(e))
    for s in scores:
        s["evidence"] = by_score.get(s["id"], [])
    return scores


@router.get("/assessments/{score_id}")
def get_assessment(score_id: int, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    """One criterion score with its quotes and the second check's verdict."""
    score = assessments.get(conn, score_id)
    if score is None:
        raise HTTPException(404, f"No criterion score {score_id}")
    return {**dict(score), "evidence": [dict(e) for e in assessments.evidence_for(conn, [score_id])]}


@router.get("/time-measurements")
def list_time_measurements(ticker: str | None = None, time_type: str | None = None,
                           grade: str | None = None, include_unverified: bool = False,
                           conn: psycopg.Connection = Depends(get_conn)) -> list[dict]:
    from agentic_ai.kpis.teg import display, result_for

    rows = []
    for m in measurements.list_measurements(conn, ticker and ticker.upper(), time_type, not include_unverified):
        r = result_for(m)
        item = {**dict(m), "evidence_grade": r["evidence_grade"], "display": display(r), "label": r["label"]}
        if not grade or item["evidence_grade"] == grade:
            rows.append(item)
    return rows
