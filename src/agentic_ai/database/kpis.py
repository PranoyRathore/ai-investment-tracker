"""KPI results and their inputs (lineage)."""

import psycopg
from psycopg.types.json import Jsonb

VALUE_FIELDS = ["status", "value", "value_low", "value_high", "bound", "unit", "label",
                "evidence_grade", "evidence_tier", "reason"]
INPUT_SOURCES = ["disclosure_id", "financial_fact_id", "criterion_score_id", "time_measurement_id"]


def replace_values(conn: psycopg.Connection, kpi_id: str, ticker: str, results: list[dict],
                   run_id: int, fiscal_period: str | None = None) -> int:
    """Replace a company's results for one KPI (for one period, if given) with new ones."""
    if fiscal_period is None:
        conn.execute("DELETE FROM kpi_values WHERE kpi_id = %s AND ticker = %s", (kpi_id, ticker))
    else:
        conn.execute("DELETE FROM kpi_values WHERE kpi_id = %s AND ticker = %s AND fiscal_period = %s",
                     (kpi_id, ticker, fiscal_period))
    for r in results:
        value_id = conn.execute(
            "INSERT INTO kpi_values (kpi_id, ticker, fiscal_period, workflow, status, value, value_low, "
            "value_high, bound, unit, label, evidence_grade, evidence_tier, reason, details, run_id) "
            "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (kpi_id, ticker, r.get("fiscal_period") or "", r.get("workflow") or "",
             *[r.get(f) for f in VALUE_FIELDS], Jsonb(r.get("details") or {}), run_id),
        ).fetchone()["id"]
        with conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO kpi_value_inputs (kpi_value_id, input_name, input_value, disclosure_id, "
                "financial_fact_id, criterion_score_id, time_measurement_id) "
                "VALUES (%s, %s, %s, %s, %s, %s, %s)",
                [(value_id, i["input_name"], i.get("input_value"), *[i.get(s) for s in INPUT_SOURCES])
                 for i in r.get("inputs") or []],
            )
    return len(results)


def list_values(conn: psycopg.Connection, kpi_id: str | None = None, ticker: str | None = None) -> list[dict]:
    return conn.execute(
        "SELECT v.*, c.name AS company FROM kpi_values v JOIN companies c USING (ticker) "
        "WHERE (%(kpi)s::text IS NULL OR v.kpi_id = %(kpi)s) "
        "AND (%(ticker)s::text IS NULL OR v.ticker = %(ticker)s) "
        "ORDER BY v.kpi_id, v.ticker, v.fiscal_period, v.workflow",
        {"kpi": kpi_id, "ticker": ticker},
    ).fetchall()


def get_value(conn: psycopg.Connection, value_id: int) -> dict | None:
    return conn.execute(
        "SELECT v.*, c.name AS company FROM kpi_values v JOIN companies c USING (ticker) WHERE v.id = %s",
        (value_id,),
    ).fetchone()


def inputs_for(conn: psycopg.Connection, value_id: int) -> list[dict]:
    return conn.execute("SELECT * FROM kpi_value_inputs WHERE kpi_value_id = %s ORDER BY id",
                        (value_id,)).fetchall()
