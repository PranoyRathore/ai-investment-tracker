"""KPI calculation (KPI flow, last stage): turns reviewed evidence into KPI values with
lineage. Values come from code, so recalculating after a definition change is always safe."""

import logging

import psycopg

from agentic_ai.database import assessments, documents, measurements
from agentic_ai.database import kpis as kdb
from agentic_ai.kpis import rubric, teg
from agentic_ai.kpis.formula import FormulaError, evaluate

log = logging.getLogger("agentic_ai.kpis")


def calculate_rubric(conn: psycopg.Connection, kpi: dict, ticker: str, run_id: int) -> list[dict]:
    periods = [r["fiscal_period"] for r in conn.execute(
        "SELECT DISTINCT fiscal_period FROM criterion_scores WHERE kpi_id = %s AND ticker = %s "
        "AND superseded_by_run_id IS NULL ORDER BY 1", (kpi["id"], ticker)).fetchall()]
    kinds = documents.kinds_for_company(conn, ticker)
    results = [rubric.compute(kpi, ticker, p, assessments.active(conn, kpi["id"], ticker, p), kinds)
               for p in periods]
    if not results:
        results = [{"fiscal_period": "", "status": "not_computable", "evidence_tier": kpi.get("evidence_tier"),
                    "reason": "not assessed yet: run the assess stage", "details": {"document_kinds": kinds},
                    "inputs": []}]
    kdb.replace_values(conn, kpi["id"], ticker, results, run_id)
    return results


def calculate_measurement(conn: psycopg.Connection, kpi: dict, ticker: str, run_id: int) -> list[dict]:
    rows = measurements.usable(conn, kpi["id"], ticker)
    results = teg.company_results(rows, kpi.get("formula") or teg.DEFAULT_FORMULA)
    kinds = documents.kinds_for_company(conn, ticker)
    for r in results:
        r.setdefault("details", {})["document_kinds"] = kinds
        if r["status"] != "computed":
            r["evidence_tier"] = kpi.get("evidence_tier")
    kdb.replace_values(conn, kpi["id"], ticker, results, run_id)
    return results


def calculate_formula(conn: psycopg.Connection, kpi: dict, ticker: str, run_id: int) -> list[dict]:
    """Formula KPIs from disclosures and financial facts, per fiscal year (kept for later KPIs)."""
    years = [r["y"] for r in conn.execute(
        "SELECT DISTINCT left(fiscal_period, 4) AS y FROM documents WHERE ticker = %s "
        "AND fiscal_period IS NOT NULL ORDER BY 1", (ticker,)).fetchall()]
    results = []
    for year in years:
        values, inputs, reason = {}, [], None
        for name, spec in kpi["inputs"].items():
            value, used = _input_value(conn, ticker, year, spec)
            values[name] = value
            inputs += [{**u, "input_name": name} for u in used]
        try:
            value = evaluate(kpi["formula"], values)
            status = "computed"
        except FormulaError as e:
            value, status, reason = None, "not_computable", str(e)
        results.append({"fiscal_period": year, "status": status, "value": value, "reason": reason,
                        "unit": kpi.get("unit"), "evidence_tier": kpi.get("evidence_tier"),
                        "inputs": inputs if status == "computed" else [], "details": {"inputs": values}})
    kdb.replace_values(conn, kpi["id"], ticker, results, run_id)
    return results


def _input_value(conn, ticker: str, year: str, spec: dict) -> tuple[float | None, list[dict]]:
    if spec.get("source") == "disclosures":
        f = spec.get("filter") or {}
        rows = conn.execute(
            "SELECT id, amount_value, duplicate_of_disclosure_id FROM visible_disclosures "
            "WHERE ticker = %s AND left(fiscal_period, 4) = %s "
            "AND (%s::text IS NULL OR disclosure_type = %s) AND (%s::text IS NULL OR scope = %s)",
            (ticker, year, f.get("disclosure_type"), f.get("disclosure_type"), f.get("scope"), f.get("scope")),
        ).fetchall()
        agg = spec.get("aggregate", "count")
        if agg == "deduplicated_sum":
            rows = [r for r in rows if r["duplicate_of_disclosure_id"] is None and r["amount_value"] is not None]
        if agg == "count":
            return float(len(rows)), [{"input_value": 1, "disclosure_id": r["id"]} for r in rows]
        rows = [r for r in rows if r["amount_value"] is not None]
        if not rows:
            return None, []
        return (sum(r["amount_value"] for r in rows),
                [{"input_value": r["amount_value"], "disclosure_id": r["id"]} for r in rows])
    if spec.get("source") == "financials":
        row = conn.execute(
            "SELECT id, value FROM financial_facts WHERE ticker = %s AND tag = ANY(%s) "
            "AND fiscal_year = %s AND fiscal_part = 'FY' ORDER BY filed_on DESC LIMIT 1",
            (ticker, spec.get("tags") or [], int(year)),
        ).fetchone()
        return (row["value"], [{"input_value": row["value"], "financial_fact_id": row["id"]}]) if row else (None, [])
    return None, []


CALCULATORS = {"rubric": calculate_rubric, "measurement": calculate_measurement,
               "formula": calculate_formula}


def calculate(conn: psycopg.Connection, kpi: dict, ticker: str, run_id: int) -> list[dict]:
    results = CALCULATORS[kpi["method"]](conn, kpi, ticker, run_id)
    conn.commit()
    return results
