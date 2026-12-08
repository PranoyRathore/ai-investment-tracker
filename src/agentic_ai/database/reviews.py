"""Human review decisions and the review queue."""

import json
from datetime import date, datetime
from decimal import Decimal

import psycopg
from psycopg.types.json import Jsonb


def _jsonable(row: dict | None) -> dict | None:
    if row is None:
        return None

    def conv(v):
        if isinstance(v, (date, datetime)):
            return v.isoformat()
        if isinstance(v, Decimal):
            return float(v)
        if hasattr(v, "tolist"):
            return None  # vectors aren't worth keeping in the history
        return v

    return json.loads(json.dumps({k: conv(v) for k, v in row.items()}, default=str))


def record(conn: psycopg.Connection, target_type: str, target_key, decision: str,
           before: dict | None, after: dict | None, note: str | None,
           parent_review_id: int | None = None) -> int:
    return conn.execute(
        "INSERT INTO reviews (target_type, target_key, decision, before_json, after_json, note, parent_review_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (target_type, str(target_key), decision, Jsonb(_jsonable(before)), Jsonb(_jsonable(after)), note,
         parent_review_id),
    ).fetchone()["id"]


def recent(conn: psycopg.Connection, limit: int = 20) -> list[dict]:
    """The latest top-level decisions, with how many decisions came from each (copies, card
    disclosures) and a short label for what was decided."""
    return conn.execute(
        """
        SELECT r.id, r.target_type, r.target_key, r.decision, r.note, r.created_at, r.undone_at,
               (SELECT count(*) FROM reviews c WHERE c.parent_review_id = r.id) AS follow_ons,
               coalesce(r.after_json ->> 'summary', r.after_json ->> 'name', r.after_json ->> 'criterion',
                        r.after_json ->> 'workflow', r.before_json ->> 'summary') AS label,
               coalesce(r.after_json ->> 'ticker', r.before_json ->> 'ticker') AS ticker
        FROM reviews r WHERE r.parent_review_id IS NULL
        ORDER BY r.id DESC LIMIT %s
        """,
        (limit,),
    ).fetchall()


# Fields an undo puts back, per kind of review target: (table, fields).
RESTORE = {
    "disclosure": ("disclosures", ["review_status", "disclosure_type", "summary", "initiative_name",
                                   "initiative_stage", "business_function", "amount_value", "amount_unit",
                                   "amount_text", "period_covered", "scope", "metric_name", "metric_value",
                                   "metric_unit", "direction", "is_forward_looking", "initiative_id",
                                   "link_status", "link_confidence", "decision_copied_from"]),
    "link": ("disclosures", ["initiative_id", "link_status", "link_confidence"]),
    "initiative": ("initiatives", ["review_status", "name", "merged_into_id"]),
    "criterion_score": ("criterion_scores", ["review_status", "reviewed_score"]),
    "time_measurement": ("time_measurements", ["review_status", "workflow", "before_value", "before_low",
                                               "before_high", "before_unit", "before_bound", "after_value",
                                               "after_low", "after_high", "after_unit", "after_bound",
                                               "reduction_value", "reduction_bound", "reduction_kind",
                                               "reduction_low", "reduction_high", "time_type",
                                               "what_changed", "achieved", "attribution", "own_process"]),
    "target_outcome": ("target_outcomes", ["review_status"]),
}


def undo(conn: psycopg.Connection, review_id: int) -> list[dict]:
    """Put back the values from before a decision and every decision that came from it.
    Refused when the decision was already undone or a later decision changed the same item.
    Returns the reviews undone."""
    from psycopg import sql

    top = conn.execute("SELECT * FROM reviews WHERE id = %s", (review_id,)).fetchone()
    if top is None:
        raise KeyError(review_id)
    if top["undone_at"] is not None:
        raise ValueError("That decision was already undone")
    group = [top, *conn.execute("SELECT * FROM reviews WHERE parent_review_id = %s ORDER BY id",
                                (review_id,)).fetchall()]
    for r in group:
        later = conn.execute(
            "SELECT id FROM reviews WHERE target_type = %s AND target_key = %s AND id > %s "
            "AND undone_at IS NULL AND id <> ALL(%s) LIMIT 1",
            (r["target_type"], r["target_key"], r["id"], [g["id"] for g in group]),
        ).fetchone()
        if later:
            raise ValueError(f"A later decision (#{later['id']}) changed {r['target_type']} {r['target_key']}; "
                             "undo that one first")
    columns = {}
    for r in reversed(group):
        table, fields = RESTORE[r["target_type"]]
        if table not in columns:
            columns[table] = {c["column_name"] for c in conn.execute(
                "SELECT column_name FROM information_schema.columns WHERE table_name = %s", (table,))}
        before = r["before_json"] or {}
        keep = [f for f in fields if f in before and f in columns[table]]
        if not keep:
            continue
        conn.execute(sql.SQL("UPDATE {} SET {} WHERE id = %s").format(
            sql.Identifier(table),
            sql.SQL(", ").join(sql.SQL("{} = %s").format(sql.Identifier(f)) for f in keep)),
            [*(before[f] for f in keep), int(r["target_key"])])
    conn.execute("UPDATE reviews SET undone_at = now() WHERE id = ANY(%s)", ([g["id"] for g in group],))
    return group


def history(conn: psycopg.Connection, target_type: str, target_key) -> list[dict]:
    return conn.execute(
        "SELECT * FROM reviews WHERE target_type = %s AND target_key = %s ORDER BY id DESC",
        (target_type, str(target_key)),
    ).fetchall()


def queue(conn: psycopg.Connection, kind: str | None = None, ticker: str | None = None,
          limit: int = 50, review_below: float = 0.7, problem: str | None = None) -> list[dict]:
    """Items most in need of attention first: initiative cards, disclosures the judge dropped,
    low-confidence links, criterion scores the second check disagreed with (or whose quotes
    failed), and time measurements. `problem` filters on the judge's or the check's reason."""
    return conn.execute(
        """
        SELECT * FROM (
            -- Proposed initiatives, one card each: approving or rejecting the card decides its
            -- disclosures too.
            SELECT 'initiative' AS kind, i.id::text AS key, i.ticker, max(d.fiscal_period) AS fiscal_period,
                   0.25::float8 AS priority,
                   i.name || ' · ' || count(d.id) || CASE WHEN count(d.id) = 1 THEN ' disclosure' ELSE ' disclosures' END AS title,
                   i.description AS quote, (array_agg(d.passage_id ORDER BY d.fiscal_period DESC))[1] AS passage_id,
                   (array_agg(d.document_id ORDER BY d.fiscal_period DESC))[1] AS document_id,
                   NULL::text AS detail, NULL::text AS problem
            FROM initiatives i JOIN visible_disclosures d ON d.initiative_id = i.id
            WHERE i.review_status = 'proposed' AND i.merged_into_id IS NULL
            GROUP BY i.id
            UNION ALL
            -- Disclosures the judge dropped (hidden until reviewed) or hasn't checked yet; ones
            -- the judge kept need no review. Identical quotes (same company) are one item: the
            -- decision applies to every copy.
            SELECT 'disclosure', g.id::text, g.ticker, g.fiscal_period,
                   CASE WHEN g.judge_verdict = 'drop' THEN 0.3 ELSE coalesce(g.confidence, 0.5) END,
                   CASE WHEN g.copies > 1 THEN '(' || g.copies || ' identical) ' ELSE '' END || coalesce(g.summary, ''),
                   g.exact_quote, g.passage_id, g.document_id, g.disclosure_type,
                   coalesce(g.judge_problem, 'not checked')
            FROM (
                SELECT d.*, count(*) OVER (PARTITION BY d.ticker, d.quote_key) AS copies,
                       row_number() OVER (PARTITION BY d.ticker, d.quote_key ORDER BY d.fiscal_period DESC NULLS LAST, d.id) AS rn
                FROM disclosures d
                WHERE d.quote_verified AND d.superseded_by_run_id IS NULL
                  AND d.review_status = 'unreviewed' AND d.disclosure_type <> 'risk_boilerplate'
                  AND d.judge_verdict IS DISTINCT FROM 'keep'
            ) g
            WHERE g.rn = 1
            UNION ALL
            SELECT 'link', d.id::text, d.ticker, d.fiscal_period, coalesce(d.link_confidence, 0.5),
                   'Link "' || d.initiative_name || '" to "' || i.name || '"', d.exact_quote,
                   d.passage_id, d.document_id, i.id::text, 'low link confidence'
            FROM visible_disclosures d JOIN initiatives i ON i.id = d.initiative_id
            WHERE d.link_status = 'proposed' AND d.link_confidence < %(below)s
            UNION ALL
            -- Criterion scores, unless the second check agreed and any quotes passed the check.
            SELECT 'criterion_score', s.id::text, s.ticker, s.fiscal_period,
                   CASE WHEN s.score > 0 AND NOT s.evidence_verified THEN 0.1
                        WHEN s.check_verdict = 'disagree' THEN 0.35 ELSE 0.6 END,
                   s.dimension || ' / ' || s.criterion || ': ' || s.score, s.rationale,
                   (SELECT e.passage_id FROM criterion_evidence e WHERE e.criterion_score_id = s.id
                    ORDER BY e.quote_verified DESC, e.id LIMIT 1),
                   (SELECT e.document_id FROM criterion_evidence e WHERE e.criterion_score_id = s.id
                    ORDER BY e.quote_verified DESC, e.id LIMIT 1),
                   s.kpi_id,
                   CASE WHEN s.score > 0 AND NOT s.evidence_verified THEN 'quote check failed'
                        WHEN s.check_verdict = 'disagree' THEN 'check disagrees'
                        ELSE 'not checked' END
            FROM criterion_scores s
            WHERE s.superseded_by_run_id IS NULL AND s.review_status = 'unreviewed'
              AND NOT (s.check_verdict IS NOT DISTINCT FROM 'agree' AND (s.score = 0 OR s.evidence_verified))
            UNION ALL
            SELECT 'time_measurement', m.id::text, m.ticker, m.fiscal_period,
                   CASE WHEN m.quote_verified AND m.numbers_verified AND m.attribution_verified THEN 0.4 ELSE 0.2 END,
                   m.workflow || ' (TEG-' || coalesce(m.time_type, '?') || ')', m.exact_quote,
                   m.passage_id, m.document_id, m.kpi_id,
                   CASE WHEN NOT (m.quote_verified AND m.numbers_verified) THEN 'check failed'
                        WHEN NOT m.attribution_verified THEN 'attribution not found'
                        ELSE 'new measurement' END
            FROM time_measurements m
            WHERE m.superseded_by_run_id IS NULL AND m.review_status = 'unreviewed'
              AND m.attribution IN ('ai', 'digital') AND m.own_process
              AND m.what_changed = 'time' AND m.achieved
              AND (m.reduction_value IS NOT NULL OR m.reduction_low IS NOT NULL
                   OR (coalesce(m.before_value, m.before_low, m.before_high) IS NOT NULL
                       AND coalesce(m.after_value, m.after_low, m.after_high) IS NOT NULL))
        ) q
        WHERE (%(kind)s::text IS NULL OR kind = %(kind)s)
          AND (%(ticker)s::text IS NULL OR ticker = %(ticker)s)
          AND (%(problem)s::text IS NULL OR problem = %(problem)s)
        ORDER BY priority, kind, key
        LIMIT %(limit)s
        """,
        {"kind": kind, "ticker": ticker, "limit": limit, "below": review_below, "problem": problem},
    ).fetchall()


def problems(conn: psycopg.Connection, review_below: float = 0.7) -> dict[str, int]:
    """Reasons items are in the queue, with counts, for the filter list."""
    counts: dict[str, int] = {}
    for r in queue(conn, limit=100000, review_below=review_below):
        if r["problem"]:
            counts[r["problem"]] = counts.get(r["problem"], 0) + 1
    return counts


def queue_counts(conn: psycopg.Connection) -> dict[str, int]:
    rows = queue(conn, limit=100000)
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["kind"]] = counts.get(r["kind"], 0) + 1
    return counts
