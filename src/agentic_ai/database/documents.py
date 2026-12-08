"""Companies and documents: one document row per file, with its processing status."""

from datetime import datetime, timedelta, timezone

import psycopg
from psycopg import sql

STATUSES = ("pending", "chunked", "ready", "failed", "needs_attention", "not_available")


def sync_companies(conn: psycopg.Connection, details: dict[str, dict], ciks: dict[str, int]) -> int:
    """Insert or update the configured companies. Returns how many rows were written."""
    rows = [(t, ciks.get(t), d.get("name") or t) for t, d in details.items()]
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO companies (ticker, cik, name) VALUES (%s, %s, %s) "
            "ON CONFLICT (ticker) DO UPDATE SET cik = COALESCE(EXCLUDED.cik, companies.cik), "
            "name = EXCLUDED.name",
            rows,
        )
    return len(rows)


def list_companies(conn: psycopg.Connection) -> list[dict]:
    return conn.execute("SELECT ticker, cik, name FROM companies ORDER BY ticker").fetchall()


def ensure_company(conn: psycopg.Connection, ticker: str, name: str | None = None) -> None:
    conn.execute(
        "INSERT INTO companies (ticker, name) VALUES (%s, %s) ON CONFLICT (ticker) DO NOTHING",
        (ticker, name or ticker),
    )


def get(conn: psycopg.Connection, document_id: int) -> dict | None:
    return conn.execute("SELECT * FROM documents WHERE id = %s", (document_id,)).fetchone()


def find_version(conn: psycopg.Connection, raw_path: str, content_hash: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM documents WHERE raw_path = %s AND content_hash = %s",
        (raw_path, content_hash),
    ).fetchone()


def current_for_path(conn: psycopg.Connection, raw_path: str) -> dict | None:
    return conn.execute(
        "SELECT * FROM documents WHERE raw_path = %s AND is_current ORDER BY id DESC LIMIT 1",
        (raw_path,),
    ).fetchone()


def insert(conn: psycopg.Connection, fields: dict) -> int:
    """Insert a document row and return its id."""
    columns = list(fields)
    query = sql.SQL("INSERT INTO documents ({}) VALUES ({}) RETURNING id").format(
        sql.SQL(", ").join(map(sql.Identifier, columns)),
        sql.SQL(", ").join(sql.Placeholder(c) for c in columns),
    )
    return conn.execute(query, fields).fetchone()["id"]


def update(conn: psycopg.Connection, document_id: int, **fields) -> None:
    if not fields:
        return
    assignments = sql.SQL(", ").join(
        sql.SQL("{} = {}").format(sql.Identifier(k), sql.Placeholder(k)) for k in fields
    )
    query = sql.SQL("UPDATE documents SET {}, updated_at = now() WHERE id = %(_id)s").format(
        assignments
    )
    conn.execute(query, {**fields, "_id": document_id})


def mark_not_current(conn: psycopg.Connection, document_id: int) -> None:
    update(conn, document_id, is_current=False)


def mark_invalid(conn: psycopg.Connection, document_id: int, reason: str) -> int:
    """Mark a document's content as wrong. Its passages are removed so nothing can search or
    cite them (this fails, and changes nothing, if any disclosure, score or measurement still
    cites one); the row and the raw file stay. Returns the number of passages removed."""
    removed = conn.execute("DELETE FROM passages WHERE document_id = %s", (document_id,)).rowcount
    update(conn, document_id, status="invalid", last_error=reason, passage_count=0, embedded_count=0)
    return removed


def record_failure(
    conn: psycopg.Connection, document_id: int, error: str, max_attempts: int, backoff: list[int]
) -> str:
    """Count a failed attempt. The document retries later, or is marked failed after the last
    attempt. Returns the new status."""
    row = conn.execute(
        "SELECT attempts, status FROM documents WHERE id = %s", (document_id,)
    ).fetchone()
    attempts = row["attempts"] + 1
    if attempts >= max_attempts:
        update(conn, document_id, attempts=attempts, status="failed", last_error=error[:2000],
               next_retry_at=None)
        return "failed"
    delay = backoff[min(attempts - 1, len(backoff) - 1)] if backoff else 60
    retry_at = datetime.now(timezone.utc) + timedelta(seconds=delay)
    update(conn, document_id, attempts=attempts, last_error=error[:2000], next_retry_at=retry_at)
    return row["status"]


def due(conn: psycopg.Connection, statuses: tuple[str, ...], limit: int = 50) -> list[dict]:
    """Current documents in the given statuses whose retry time, if any, has passed."""
    return conn.execute(
        "SELECT * FROM documents WHERE is_current AND status = ANY(%s) "
        "AND (next_retry_at IS NULL OR next_retry_at <= now()) ORDER BY id LIMIT %s",
        (list(statuses), limit),
    ).fetchall()


def known_files(conn: psycopg.Connection) -> dict[str, dict]:
    """raw_path -> current row, for the catch-up scan."""
    rows = conn.execute(
        "SELECT id, raw_path, content_hash, status, fiscal_period FROM documents "
        "WHERE is_current AND raw_path IS NOT NULL"
    ).fetchall()
    return {r["raw_path"]: r for r in rows}


def set_fiscal_period(conn: psycopg.Connection, document_id: int, fiscal_period: str) -> None:
    update(conn, document_id, fiscal_period=fiscal_period)
    conn.execute(
        "UPDATE passages SET fiscal_period = %s WHERE document_id = %s", (fiscal_period, document_id)
    )


def upsert_not_available(
    conn: psycopg.Connection, ticker: str, doc_type: str, fiscal_period: str, source: str
) -> None:
    conn.execute(
        "INSERT INTO documents (ticker, doc_type, fiscal_period, source, status) "
        "VALUES (%s, %s, %s, %s, 'not_available') ON CONFLICT DO NOTHING",
        (ticker, doc_type, fiscal_period, source),
    )


def status_counts(conn: psycopg.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT status, count(*) AS n FROM documents WHERE is_current GROUP BY status"
    ).fetchall()
    counts = {s: 0 for s in STATUSES}
    counts.update({r["status"]: r["n"] for r in rows})
    return counts


def flagged(conn: psycopg.Connection, limit: int = 200) -> list[dict]:
    return conn.execute(
        "SELECT id, ticker, doc_type, raw_path, status, attempts, last_error, updated_at "
        "FROM documents WHERE is_current AND status IN ('failed', 'needs_attention') "
        "ORDER BY updated_at DESC LIMIT %s",
        (limit,),
    ).fetchall()


def list_for_company(conn: psycopg.Connection, ticker: str, statuses=("ready", "chunked")) -> list[dict]:
    return conn.execute(
        "SELECT * FROM documents WHERE ticker = %s AND is_current AND status = ANY(%s) "
        "ORDER BY fiscal_period NULLS LAST, published_on NULLS LAST, id",
        (ticker, list(statuses)),
    ).fetchall()


def coverage(conn: psycopg.Connection, tickers: list[str] | None = None) -> list[dict]:
    """Per company and quarter: whether a 10-Q/10-K and an earnings call exist, and how many
    documents have been through extraction. A quarter with no documents at all has no row."""
    return conn.execute(
        """
        SELECT ticker, fiscal_period,
               bool_or(doc_type IN ('10-K', '10-Q') AND status IN ('ready', 'chunked')) AS has_filing,
               bool_or(doc_type = 'earnings_call' AND status IN ('ready', 'chunked')) AS has_call,
               count(*) FILTER (WHERE status IN ('ready', 'chunked')) AS documents,
               count(*) FILTER (WHERE status IN ('ready', 'chunked') AND EXISTS (
                   SELECT 1 FROM stage_progress s WHERE s.document_id = documents.id AND s.stage = 'extract'
               )) AS analyzed
        FROM documents
        WHERE is_current AND fiscal_period IS NOT NULL
          AND (%(tickers)s::text[] IS NULL OR ticker = ANY(%(tickers)s))
        GROUP BY ticker, fiscal_period
        ORDER BY ticker, fiscal_period
        """,
        {"tickers": tickers},
    ).fetchall()


def kinds_for_company(conn: psycopg.Connection, ticker: str) -> dict[str, int]:
    rows = conn.execute(
        "SELECT doc_type, count(*) AS n FROM documents WHERE ticker = %s AND is_current "
        "AND status IN ('ready', 'chunked') GROUP BY doc_type ORDER BY doc_type",
        (ticker,),
    ).fetchall()
    return {r["doc_type"]: r["n"] for r in rows}
