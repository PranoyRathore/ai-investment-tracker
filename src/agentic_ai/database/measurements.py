"""Time measurements for TEG: published before/after times or reductions, with quotes."""

import psycopg
from psycopg import sql

FIELDS = [
    "kpi_id", "ticker", "document_id", "passage_id", "fiscal_period", "published_on", "workflow",
    "before_value", "before_low", "before_high", "before_unit", "before_bound", "after_value",
    "after_low", "after_high", "after_unit", "after_bound", "reduction_value", "reduction_bound", "reduction_kind",
    "reduction_low", "reduction_high", "what_changed", "achieved", "time_type", "exact_quote", "attribution", "attribution_evidence", "attribution_verified", "own_process",
    "quote_verified", "numbers_verified", "model", "prompt_version", "cache_key", "run_id",
]  # fmt: skip
EDITABLE = {
    "workflow", "before_value", "before_low", "before_high", "before_unit", "before_bound",
    "after_value", "after_low", "after_high", "after_unit", "after_bound", "reduction_value",
    "reduction_bound", "reduction_kind", "reduction_low", "reduction_high", "time_type",
    "what_changed", "achieved", "attribution", "own_process",
}  # fmt: skip
# What TEG counts: an achieved change in time, quote and numbers checked, credited to AI or
# digital investment with the
# linking words found in the text, in the company's own operations, and not rejected. A
# reviewer's edit of attribution or own_process stands without the words check.
COUNTED = (
    "m.quote_verified AND m.numbers_verified AND m.review_status <> 'rejected' "
    "AND m.what_changed = 'time' AND m.achieved "
    "AND m.attribution IN ('ai', 'digital') AND m.own_process "
    "AND (m.reduction_value IS NOT NULL OR m.reduction_low IS NOT NULL OR (coalesce(m.before_value, m.before_low, m.before_high) IS NOT NULL "
    "AND coalesce(m.after_value, m.after_low, m.after_high) IS NOT NULL)) "
    "AND (m.attribution_verified OR m.review_status IN ('approved', 'edited'))"
)


def insert(conn: psycopg.Connection, row: dict) -> int:
    query = sql.SQL("INSERT INTO time_measurements ({}) VALUES ({}) RETURNING id").format(
        sql.SQL(", ").join(map(sql.Identifier, FIELDS)),
        sql.SQL(", ").join(sql.Placeholder(f) for f in FIELDS),
    )
    return conn.execute(query, {f: row.get(f) for f in FIELDS}).fetchone()["id"]


def active_for_company(conn: psycopg.Connection, kpi_id: str, ticker: str) -> list[dict]:
    return conn.execute(
        "SELECT * FROM time_measurements WHERE kpi_id = %s AND ticker = %s "
        "AND superseded_by_run_id IS NULL ORDER BY published_on NULLS LAST, fiscal_period, id",
        (kpi_id, ticker),
    ).fetchall()


def supersede(conn: psycopg.Connection, ids: list[int], run_id: int) -> None:
    if ids:
        conn.execute("UPDATE time_measurements SET superseded_by_run_id = %s WHERE id = ANY(%s)",
                     (run_id, ids))


def usable(conn: psycopg.Connection, kpi_id: str, ticker: str) -> list[dict]:
    """Measurements the calculator may use (see COUNTED)."""
    return conn.execute(
        "SELECT m.*, d.doc_type FROM time_measurements m JOIN documents d ON d.id = m.document_id "
        "WHERE m.kpi_id = %s AND m.ticker = %s AND m.superseded_by_run_id IS NULL "
        f"AND {COUNTED} "
        "ORDER BY m.published_on NULLS LAST, m.fiscal_period, m.id",
        (kpi_id, ticker),
    ).fetchall()


def get(conn: psycopg.Connection, measurement_id: int) -> dict | None:
    return conn.execute("SELECT * FROM time_measurements WHERE id = %s", (measurement_id,)).fetchone()


def list_measurements(conn: psycopg.Connection, ticker: str | None = None, time_type: str | None = None,
                      verified_only: bool = True) -> list[dict]:
    return conn.execute(
        "SELECT m.*, c.name AS company, d.doc_type, d.source_url FROM time_measurements m "
        "JOIN companies c USING (ticker) JOIN documents d ON d.id = m.document_id "
        "WHERE m.superseded_by_run_id IS NULL AND m.review_status <> 'rejected' "
        "AND (%(ticker)s::text IS NULL OR m.ticker = %(ticker)s) "
        "AND (%(tt)s::text IS NULL OR m.time_type = %(tt)s) "
        f"AND (NOT %(verified)s OR ({COUNTED})) "
        "ORDER BY m.ticker, m.published_on NULLS LAST, m.id",
        {"ticker": ticker, "tt": time_type, "verified": verified_only},
    ).fetchall()


def apply_review(conn: psycopg.Connection, measurement_id: int, decision: str, edits: dict | None) -> dict:
    before = get(conn, measurement_id)
    if before is None:
        raise KeyError(measurement_id)
    changes = {k: v for k, v in (edits or {}).items() if k in EDITABLE}
    status = {"approved": "approved", "edited": "edited", "rejected": "rejected"}[decision]
    assignments = [sql.SQL("review_status = {}").format(sql.Literal(status))]
    assignments += [sql.SQL("{} = {}").format(sql.Identifier(k), sql.Literal(v)) for k, v in changes.items()]
    conn.execute(sql.SQL("UPDATE time_measurements SET {} WHERE id = {}").format(
        sql.SQL(", ").join(assignments), sql.Literal(measurement_id)))
    return before
