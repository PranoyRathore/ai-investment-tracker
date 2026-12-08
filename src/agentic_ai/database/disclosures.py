"""Disclosures: one row per company statement, with its exact quote and structured fields."""

import psycopg
from psycopg import sql

from agentic_ai.analysis.verify import normalize

FIELDS = [
    "document_id", "passage_id", "passage_text_hash", "run_id", "ticker", "fiscal_period",
    "published_on", "exact_quote", "speaker_role", "disclosure_type", "summary",
    "initiative_name", "initiative_stage", "business_function", "amount_value", "amount_unit",
    "amount_text", "period_covered", "scope", "metric_name", "metric_value", "metric_unit",
    "direction", "is_forward_looking", "confidence", "quote_verified", "model", "prompt_version",
]  # fmt: skip
EDITABLE = {
    "disclosure_type", "summary", "initiative_name", "initiative_stage", "business_function",
    "amount_value", "amount_unit", "amount_text", "period_covered", "scope", "metric_name",
    "metric_value", "metric_unit", "direction", "is_forward_looking",
}  # fmt: skip


def insert(conn: psycopg.Connection, row: dict) -> int:
    query = sql.SQL("INSERT INTO disclosures ({}) VALUES ({}) RETURNING id").format(
        sql.SQL(", ").join(map(sql.Identifier, FIELDS)),
        sql.SQL(", ").join(sql.Placeholder(f) for f in FIELDS),
    )
    values = {f: row.get(f) for f in FIELDS}
    values["is_forward_looking"] = bool(values["is_forward_looking"])
    values["quote_verified"] = bool(values["quote_verified"])
    return conn.execute(query, values).fetchone()["id"]


def active_for_document(conn: psycopg.Connection, document_id: int) -> list[dict]:
    return conn.execute(
        "SELECT * FROM disclosures WHERE document_id = %s AND superseded_by_run_id IS NULL",
        (document_id,),
    ).fetchall()


def supersede(conn: psycopg.Connection, ids: list[int], run_id: int) -> None:
    if ids:
        conn.execute(
            "UPDATE disclosures SET superseded_by_run_id = %s WHERE id = ANY(%s)", (run_id, ids)
        )


def get(conn: psycopg.Connection, disclosure_id: int) -> dict | None:
    return conn.execute("SELECT * FROM disclosures WHERE id = %s", (disclosure_id,)).fetchone()


def _list_where(f: dict) -> sql.Composable:
    parts: list[sql.Composable] = [sql.SQL("TRUE")]
    if f.get("tickers"):
        parts.append(sql.SQL("d.ticker = ANY({})").format(sql.Literal(list(f["tickers"]))))
    if f.get("types"):
        parts.append(sql.SQL("d.disclosure_type = ANY({})").format(sql.Literal(list(f["types"]))))
    if f.get("scopes"):
        parts.append(sql.SQL("d.scope = ANY({})").format(sql.Literal(list(f["scopes"]))))
    if f.get("period_from"):
        parts.append(sql.SQL("d.fiscal_period >= {}").format(sql.Literal(f["period_from"])))
    if f.get("period_to"):
        parts.append(sql.SQL("d.fiscal_period <= {}").format(sql.Literal(f["period_to"])))
    if f.get("review_status"):
        parts.append(sql.SQL("d.review_status = {}").format(sql.Literal(f["review_status"])))
    if f.get("initiative_id"):
        parts.append(sql.SQL("d.initiative_id = {}").format(sql.Literal(int(f["initiative_id"]))))
    if f.get("doc_types"):
        parts.append(sql.SQL("doc.doc_type = ANY({})").format(sql.Literal(list(f["doc_types"]))))
    if not f.get("include_boilerplate"):
        parts.append(sql.SQL("d.disclosure_type <> 'risk_boilerplate'"))
    if f.get("q"):
        parts.append(
            sql.SQL(
                "to_tsvector('english', d.exact_quote || ' ' || coalesce(d.summary, '') || ' ' || "
                "coalesce(d.initiative_name, '')) @@ websearch_to_tsquery('english', {})"
            ).format(sql.Literal(f["q"]))
        )
    if f.get("ids"):
        parts.append(sql.SQL("d.id = ANY({})").format(sql.Literal([int(i) for i in f["ids"]])))
    return sql.SQL(" AND ").join(parts)


def list_visible(conn: psycopg.Connection, filters: dict, limit: int = 100, offset: int = 0) -> tuple[list[dict], int]:
    where = _list_where(filters)
    rows = conn.execute(
        sql.SQL(
            "SELECT d.*, doc.doc_type, doc.source, doc.source_url, c.name AS company, "
            "i.name AS initiative "
            "FROM visible_disclosures d JOIN documents doc ON doc.id = d.document_id "
            "JOIN companies c ON c.ticker = d.ticker LEFT JOIN initiatives i ON i.id = d.initiative_id "
            "WHERE {where} ORDER BY d.fiscal_period DESC NULLS LAST, d.ticker, d.id "
            "LIMIT %s OFFSET %s"
        ).format(where=where),
        (limit, offset),
    ).fetchall()
    total = conn.execute(
        sql.SQL(
            "SELECT count(*) AS n FROM visible_disclosures d JOIN documents doc ON doc.id = d.document_id "
            "WHERE {where}"
        ).format(where=where)
    ).fetchone()["n"]
    return rows, total


def for_linking(conn: psycopg.Connection, ticker: str) -> list[dict]:
    """Unlinked disclosures that name a program, oldest first."""
    return conn.execute(
        "SELECT * FROM visible_disclosures WHERE ticker = %s AND initiative_id IS NULL "
        "AND initiative_name IS NOT NULL AND disclosure_type <> 'risk_boilerplate' "
        "AND link_status IS DISTINCT FROM 'rejected' "
        "ORDER BY fiscal_period NULLS LAST, published_on NULLS LAST, id",
        (ticker,),
    ).fetchall()


def set_link(conn: psycopg.Connection, disclosure_id: int, initiative_id: int | None,
             confidence: float | None, status: str | None) -> None:
    conn.execute(
        "UPDATE disclosures SET initiative_id = %s, link_confidence = %s, link_status = %s "
        "WHERE id = %s",
        (initiative_id, confidence, status, disclosure_id),
    )


def for_initiative(conn: psycopg.Connection, initiative_id: int) -> list[dict]:
    return conn.execute(
        "SELECT d.*, doc.doc_type, doc.source_url FROM visible_disclosures d "
        "JOIN documents doc ON doc.id = d.document_id WHERE d.initiative_id = %s "
        "ORDER BY d.fiscal_period NULLS LAST, d.published_on NULLS LAST, d.id",
        (initiative_id,),
    ).fetchall()


def mark_duplicates(conn: psycopg.Connection, ticker: str) -> int:
    """Point repeats of the same fact at its first disclosure, so amounts aren't counted
    twice: the same quote again, or the same amount, type and scope in the same year."""
    rows = conn.execute(
        "SELECT id, exact_quote, disclosure_type, scope, amount_value, amount_unit, fiscal_period "
        "FROM visible_disclosures WHERE ticker = %s "
        "ORDER BY fiscal_period NULLS LAST, published_on NULLS LAST, id",
        (ticker,),
    ).fetchall()
    first_by_quote: dict[str, int] = {}
    first_by_amount: dict[tuple, int] = {}
    updates = []
    for r in rows:
        dup = first_by_quote.get(normalize(r["exact_quote"]))
        amount_key = None
        if r["amount_value"] is not None:
            amount_key = (r["disclosure_type"], r["scope"], r["amount_value"], r["amount_unit"],
                          (r["fiscal_period"] or "")[:4])
            dup = dup or first_by_amount.get(amount_key)
        if dup:
            updates.append((dup, r["id"]))
        else:
            first_by_quote[normalize(r["exact_quote"])] = r["id"]
            if amount_key:
                first_by_amount[amount_key] = r["id"]
    with conn.cursor() as cur:
        cur.execute(
            "UPDATE disclosures SET duplicate_of_disclosure_id = NULL WHERE ticker = %s", (ticker,)
        )
        cur.executemany(
            "UPDATE disclosures SET duplicate_of_disclosure_id = %s WHERE id = %s", updates
        )
    return len(updates)


def apply_review(conn: psycopg.Connection, disclosure_id: int, decision: str, edits: dict | None) -> dict:
    """Save a reviewer's decision on the row. Returns the row before the change."""
    before = get(conn, disclosure_id)
    if before is None:
        raise KeyError(disclosure_id)
    changes = {k: v for k, v in (edits or {}).items() if k in EDITABLE}
    status = {"approved": "approved", "edited": "edited", "rejected": "rejected"}[decision]
    assignments = [sql.SQL("review_status = {}").format(sql.Literal(status))]
    assignments += [
        sql.SQL("{} = {}").format(sql.Identifier(k), sql.Literal(v)) for k, v in changes.items()
    ]
    conn.execute(
        sql.SQL("UPDATE disclosures SET {} WHERE id = {}").format(
            sql.SQL(", ").join(assignments), sql.Literal(disclosure_id)
        )
    )
    return before


def counts_by_company_period(conn: psycopg.Connection, tickers: list[str] | None = None) -> list[dict]:
    """For the Overview heatmap: disclosures per company and quarter, how many are specific
    (an amount, a metric or a named program) and how many are outcomes."""
    return conn.execute(
        """
        SELECT ticker, fiscal_period, count(*) AS disclosures,
               count(*) FILTER (WHERE amount_value IS NOT NULL OR metric_value IS NOT NULL) AS quantified,
               count(*) FILTER (WHERE amount_value IS NOT NULL OR metric_value IS NOT NULL
                                OR initiative_id IS NOT NULL) AS specific,
               count(*) FILTER (WHERE disclosure_type = 'outcome') AS outcomes,
               count(DISTINCT initiative_id) AS initiatives
        FROM visible_disclosures
        WHERE disclosure_type <> 'risk_boilerplate' AND fiscal_period IS NOT NULL
          AND duplicate_of_disclosure_id IS NULL
          AND (%(tickers)s::text[] IS NULL OR ticker = ANY(%(tickers)s))
        GROUP BY ticker, fiscal_period ORDER BY ticker, fiscal_period
        """,
        {"tickers": tickers},
    ).fetchall()


def for_judging(conn: psycopg.Connection, ticker: str, model: str, prompt_version: str) -> list[dict]:
    """Current, verified, unreviewed disclosures not yet judged by this model and prompt."""
    return conn.execute(
        "SELECT * FROM disclosures WHERE ticker = %s AND quote_verified AND superseded_by_run_id IS NULL "
        "AND review_status = 'unreviewed' AND disclosure_type <> 'risk_boilerplate' "
        "AND (judge_model IS DISTINCT FROM %s OR judge_prompt_version IS DISTINCT FROM %s) "
        "ORDER BY fiscal_period NULLS LAST, id",
        (ticker, model, prompt_version),
    ).fetchall()


def set_judgment(conn: psycopg.Connection, disclosure_id: int, verdict: dict, model: str,
                 prompt_version: str) -> None:
    conn.execute(
        "UPDATE disclosures SET judge_verdict = %s, judge_problem = %s, judge_reason = %s, "
        "judge_confidence = %s, judge_model = %s, judge_prompt_version = %s WHERE id = %s",
        (verdict["verdict"], verdict["problem"], verdict["reason"], verdict["confidence"], model,
         prompt_version, disclosure_id),
    )


# --- repeated text -------------------------------------------------------------------------


def reviewed_copy(conn: psycopg.Connection, d: dict) -> dict | None:
    """The most recently reviewed disclosure with the same quote for the same company."""
    return conn.execute(
        "SELECT d.* FROM disclosures d JOIN reviews r ON r.target_type = 'disclosure' AND r.target_key = d.id::text "
        "WHERE d.ticker = %s AND d.quote_key = %s AND d.id <> %s "
        "AND d.review_status IN ('approved', 'edited', 'rejected') ORDER BY r.id DESC LIMIT 1",
        (d["ticker"], d["quote_key"], d["id"]),
    ).fetchone()


def judged_copy(conn: psycopg.Connection, d: dict, model: str, prompt_version: str) -> dict | None:
    """A disclosure with the same quote for the same company already judged by this model and prompt."""
    return conn.execute(
        "SELECT * FROM disclosures WHERE ticker = %s AND quote_key = %s AND id <> %s "
        "AND judge_verdict IS NOT NULL AND judge_model = %s AND judge_prompt_version = %s "
        "ORDER BY id LIMIT 1",
        (d["ticker"], d["quote_key"], d["id"], model, prompt_version),
    ).fetchone()


def unreviewed_copies(conn: psycopg.Connection, disclosure_id: int) -> list[dict]:
    """Current, unreviewed disclosures with the same quote as this one (same company)."""
    return conn.execute(
        "SELECT c.* FROM disclosures c JOIN disclosures d ON d.id = %s "
        "WHERE c.ticker = d.ticker AND c.quote_key = d.quote_key AND c.id <> d.id "
        "AND c.superseded_by_run_id IS NULL AND c.review_status = 'unreviewed'",
        (disclosure_id,),
    ).fetchall()


def mark_copied(conn: psycopg.Connection, disclosure_id: int, source_id: int) -> None:
    conn.execute("UPDATE disclosures SET decision_copied_from = %s WHERE id = %s", (source_id, disclosure_id))


def linked_to(conn: psycopg.Connection, initiative_ids: list[int]) -> list[dict]:
    """Current, not rejected disclosures linked to any of these initiatives."""
    return conn.execute(
        "SELECT * FROM disclosures WHERE initiative_id = ANY(%s) AND superseded_by_run_id IS NULL "
        "AND review_status <> 'rejected' ORDER BY fiscal_period NULLS LAST, id",
        (initiative_ids,),
    ).fetchall()
