"""Criterion scores for rubric KPIs, and the quotes that support them."""

import psycopg


def active(conn: psycopg.Connection, kpi_id: str, ticker: str, fiscal_period: str) -> list[dict]:
    return conn.execute(
        "SELECT * FROM criterion_scores WHERE kpi_id = %s AND ticker = %s AND fiscal_period = %s "
        "AND superseded_by_run_id IS NULL ORDER BY dimension, criterion",
        (kpi_id, ticker, fiscal_period),
    ).fetchall()


def active_one(conn: psycopg.Connection, kpi_id: str, ticker: str, fiscal_period: str,
               criterion: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM criterion_scores WHERE kpi_id = %s AND ticker = %s AND fiscal_period = %s "
        "AND criterion = %s AND superseded_by_run_id IS NULL",
        (kpi_id, ticker, fiscal_period, criterion),
    ).fetchone()


def save_score(conn: psycopg.Connection, row: dict, evidence: list[dict], run_id: int) -> int:
    """Replace the active score for this criterion with a new one and its quotes."""
    conn.execute(
        "UPDATE criterion_scores SET superseded_by_run_id = %s WHERE kpi_id = %s AND ticker = %s "
        "AND fiscal_period = %s AND criterion = %s AND superseded_by_run_id IS NULL",
        (run_id, row["kpi_id"], row["ticker"], row["fiscal_period"], row["criterion"]),
    )
    score_id = conn.execute(
        "INSERT INTO criterion_scores (kpi_id, ticker, fiscal_period, dimension, criterion, score, "
        "rationale, no_evidence, evidence_verified, model, prompt_version, cache_key, run_id) "
        "VALUES (%(kpi_id)s, %(ticker)s, %(fiscal_period)s, %(dimension)s, %(criterion)s, %(score)s, "
        "%(rationale)s, %(no_evidence)s, %(evidence_verified)s, %(model)s, %(prompt_version)s, "
        "%(cache_key)s, %(run_id)s) RETURNING id",
        {**row, "run_id": run_id},
    ).fetchone()["id"]
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO criterion_evidence (criterion_score_id, passage_id, document_id, exact_quote, "
            "quote_verified) VALUES (%s, %s, %s, %s, %s)",
            [(score_id, e["passage_id"], e["document_id"], e["exact_quote"], e["quote_verified"])
             for e in evidence],
        )
    return score_id


def retire_removed(conn: psycopg.Connection, kpi_id: str, ticker: str, fiscal_period: str,
                   criteria: list[str], run_id: int) -> int:
    """Supersede active scores for criteria no longer in the KPI definition (a criterion was
    renamed or removed), so they leave the review queue and the KPI pages."""
    return conn.execute(
        "UPDATE criterion_scores SET superseded_by_run_id = %s WHERE kpi_id = %s AND ticker = %s "
        "AND fiscal_period = %s AND superseded_by_run_id IS NULL AND NOT (criterion = ANY(%s))",
        (run_id, kpi_id, ticker, fiscal_period, list(criteria)),
    ).rowcount


def evidence_for(conn: psycopg.Connection, score_ids: list[int]) -> list[dict]:
    return conn.execute(
        "SELECT e.*, d.doc_type, d.fiscal_period, d.source_url FROM criterion_evidence e "
        "JOIN documents d ON d.id = e.document_id WHERE e.criterion_score_id = ANY(%s) ORDER BY e.id",
        (score_ids,),
    ).fetchall()


def get(conn: psycopg.Connection, score_id: int) -> dict | None:
    return conn.execute("SELECT * FROM criterion_scores WHERE id = %s", (score_id,)).fetchone()


def list_scores(conn: psycopg.Connection, kpi_id: str | None = None, ticker: str | None = None,
                fiscal_period: str | None = None) -> list[dict]:
    return conn.execute(
        "SELECT s.*, c.name AS company FROM criterion_scores s JOIN companies c USING (ticker) "
        "WHERE s.superseded_by_run_id IS NULL "
        "AND (%(kpi)s::text IS NULL OR s.kpi_id = %(kpi)s) "
        "AND (%(ticker)s::text IS NULL OR s.ticker = %(ticker)s) "
        "AND (%(period)s::text IS NULL OR s.fiscal_period = %(period)s) "
        "ORDER BY s.ticker, s.fiscal_period, s.dimension, s.criterion",
        {"kpi": kpi_id, "ticker": ticker, "period": fiscal_period},
    ).fetchall()


def apply_review(conn: psycopg.Connection, score_id: int, decision: str, new_score: float | None) -> dict:
    before = get(conn, score_id)
    if before is None:
        raise KeyError(score_id)
    status = {"approved": "approved", "edited": "edited", "rejected": "rejected"}[decision]
    conn.execute(
        "UPDATE criterion_scores SET review_status = %s, reviewed_score = %s WHERE id = %s",
        (status, new_score if decision == "edited" else None, score_id),
    )
    return before


def effective_score(row: dict) -> tuple[float, str | None]:
    """The score the calculator uses, and a note when it differs from the LLM's score."""
    if row["review_status"] == "edited" and row["reviewed_score"] is not None:
        return float(row["reviewed_score"]), "edited by reviewer"
    if row["review_status"] == "rejected":
        return 0.0, "rejected by reviewer"
    if row["score"] > 0 and not row["evidence_verified"]:
        return 0.0, "quote check failed"
    return float(row["score"]), None


def set_check(conn: psycopg.Connection, score_id: int, verdict: str, score: float, reason: str,
              model: str, prompt_version: str) -> None:
    conn.execute(
        "UPDATE criterion_scores SET check_verdict = %s, check_score = %s, check_reason = %s, "
        "check_model = %s, check_prompt_version = %s WHERE id = %s",
        (verdict, score, reason, model, prompt_version, score_id),
    )
