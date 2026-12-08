"""Passage storage, vectors and search.

Keyword search uses the generated `tsv` column. Semantic search orders by cosine distance
through the HNSW index. Hybrid search runs both in one query and merges them with
Reciprocal Rank Fusion (RRF), which works on rank positions, so the two scores never need
to be on the same scale.
"""

import hashlib
from dataclasses import dataclass, field
from datetime import date

import numpy as np
import psycopg
from psycopg import sql

RRF_K = 60
PASSAGE_COLUMNS = [
    "id", "document_id", "ticker", "doc_type", "fiscal_period", "published_on", "section",
    "speaker", "speaker_role", "call_part", "page", "position", "char_start", "char_end",
    "is_table", "text", "text_hash",
]  # fmt: skip
RESULT_COLUMNS = [c for c in PASSAGE_COLUMNS if c != "text_hash"]


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:32]


def passage_id(document_hash: str, position: int, text: str) -> str:
    """Built from the document's fingerprint, the position and the text, so a retry
    overwrites rather than duplicates, and repeated paragraphs in other filings stay apart."""
    return hashlib.sha256(f"{document_hash}|{position}|{text}".encode("utf-8")).hexdigest()[:32]


@dataclass
class Filters:
    """Optional limits shared by every search. Empty fields don't filter."""

    tickers: list[str] = field(default_factory=list)
    document_ids: list[int] = field(default_factory=list)
    doc_types: list[str] = field(default_factory=list)
    fiscal_periods: list[str] = field(default_factory=list)
    period_from: str | None = None
    period_to: str | None = None
    # Only documents published by this date. Transcripts have no date, so they count when
    # their fiscal period is no later than `period_to`.
    published_until: date | None = None
    company_speakers_only: bool = False  # leave out analysts and operators
    include_tables: bool = True

    def where(self) -> sql.Composable:
        parts: list[sql.Composable] = [sql.SQL("TRUE")]
        if self.tickers:
            parts.append(sql.SQL("ticker = ANY({})").format(sql.Literal(list(self.tickers))))
        if self.document_ids:
            parts.append(
                sql.SQL("document_id = ANY({})").format(sql.Literal([int(i) for i in self.document_ids]))
            )
        if self.doc_types:
            parts.append(sql.SQL("doc_type = ANY({})").format(sql.Literal(list(self.doc_types))))
        if self.fiscal_periods:
            parts.append(
                sql.SQL("fiscal_period = ANY({})").format(sql.Literal(list(self.fiscal_periods)))
            )
        if self.period_from:
            parts.append(sql.SQL("fiscal_period >= {}").format(sql.Literal(self.period_from)))
        if self.period_to:
            parts.append(sql.SQL("fiscal_period <= {}").format(sql.Literal(self.period_to)))
        if self.published_until:
            parts.append(
                sql.SQL("(published_on <= {d} OR (published_on IS NULL AND fiscal_period <= {p}))").format(
                    d=sql.Literal(self.published_until),
                    p=sql.Literal(self.period_to or f"{self.published_until.year}Q4"),
                )
            )
        if self.company_speakers_only:
            parts.append(sql.SQL("coalesce(speaker_role, '') NOT IN ('analyst', 'operator')"))
        if not self.include_tables:
            parts.append(sql.SQL("NOT is_table"))
        return sql.SQL(" AND ").join(parts)


# --- storage -------------------------------------------------------------------------


def save_passages(conn: psycopg.Connection, rows: list[dict]) -> int:
    """Store passages through COPY. Rows already stored (same id) are left alone, so a retry
    after a crash doesn't duplicate anything. Call inside the document's transaction."""
    if not rows:
        return 0
    conn.execute(
        "CREATE TEMP TABLE IF NOT EXISTS passages_load "
        "(LIKE passages INCLUDING DEFAULTS) ON COMMIT DELETE ROWS"
    )
    # Generated columns can't be copied into, and the temp table copies only plain ones.
    columns = sql.SQL(", ").join(map(sql.Identifier, PASSAGE_COLUMNS))
    with conn.cursor() as cur:
        with cur.copy(sql.SQL("COPY passages_load ({}) FROM STDIN").format(columns)) as copy:
            for row in rows:
                copy.write_row([row.get(c) for c in PASSAGE_COLUMNS])
        cur.execute(
            sql.SQL(
                "INSERT INTO passages ({cols}) SELECT {cols} FROM passages_load "
                "ON CONFLICT (id) DO NOTHING"
            ).format(cols=columns)
        )
        inserted = cur.rowcount
        cur.execute("DELETE FROM passages_load")
    return inserted


def count_for_document(conn: psycopg.Connection, document_id: int) -> tuple[int, int, int]:
    """(passages, passages that should have vectors, passages that have them)."""
    row = conn.execute(
        "SELECT count(*) AS total, count(*) FILTER (WHERE NOT is_table) AS embeddable, "
        "count(embedding) AS embedded FROM passages WHERE document_id = %s",
        (document_id,),
    ).fetchone()
    return row["total"], row["embeddable"], row["embedded"]


def to_embed(conn: psycopg.Connection, document_id: int, limit: int = 1000) -> list[dict]:
    """Passages of one document still waiting for a vector, with what the header needs."""
    return conn.execute(
        "SELECT p.id, p.text, p.ticker, p.doc_type, p.fiscal_period, p.section, p.speaker, "
        "c.name AS company FROM passages p JOIN companies c USING (ticker) "
        "WHERE p.document_id = %s AND p.embedding IS NULL AND NOT p.is_table "
        "ORDER BY p.position LIMIT %s",
        (document_id, limit),
    ).fetchall()


def save_vectors(conn: psycopg.Connection, items: list[tuple[str, np.ndarray]]) -> int:
    """Write vectors to passages already stored, by id, through binary COPY, without
    resending the text."""
    if not items:
        return 0
    conn.execute(
        "CREATE TEMP TABLE IF NOT EXISTS vectors_load (id text, embedding vector(768)) "
        "ON COMMIT DELETE ROWS"
    )
    with conn.cursor() as cur:
        with cur.copy("COPY vectors_load (id, embedding) FROM STDIN WITH (FORMAT BINARY)") as copy:
            copy.set_types(["text", "vector"])
            for pid, vec in items:
                copy.write_row([pid, np.asarray(vec, dtype=np.float32)])
        cur.execute(
            "UPDATE passages p SET embedding = v.embedding FROM vectors_load v WHERE p.id = v.id"
        )
        updated = cur.rowcount
        cur.execute("DELETE FROM vectors_load")
    return updated


def get(conn: psycopg.Connection, pid: str) -> dict | None:
    cols = sql.SQL(", ").join(map(sql.Identifier, PASSAGE_COLUMNS))
    return conn.execute(
        sql.SQL("SELECT {} FROM passages WHERE id = %s").format(cols), (pid,)
    ).fetchone()


def get_many(conn: psycopg.Connection, ids: list[str]) -> dict[str, dict]:
    cols = sql.SQL(", ").join(map(sql.Identifier, PASSAGE_COLUMNS))
    rows = conn.execute(
        sql.SQL("SELECT {} FROM passages WHERE id = ANY(%s)").format(cols), (list(ids),)
    ).fetchall()
    return {r["id"]: r for r in rows}


def neighbours(conn: psycopg.Connection, document_id: int, position: int, n: int = 1) -> list[dict]:
    """The passage at `position` and up to `n` passages on each side, in order."""
    return conn.execute(
        "SELECT id, position, section, speaker, text, is_table FROM passages "
        "WHERE document_id = %s AND position BETWEEN %s AND %s ORDER BY position",
        (document_id, position - n, position + n),
    ).fetchall()


# --- search --------------------------------------------------------------------------


def _any_words(query: str) -> str:
    """A websearch query matching any of the words, for long concept queries, where
    requiring every word would match almost nothing. Short words are dropped, except
    capitalised ones such as AI and ML."""
    words = [w for w in "".join(ch if ch.isalnum() else " " for ch in query).split()
             if len(w) > 2 or (len(w) == 2 and w.isupper())]
    return " or ".join(words) if words else query


def _select_results(score_sql: sql.Composable) -> sql.Composable:
    cols = sql.SQL(", ").join(sql.SQL("p.{}").format(sql.Identifier(c)) for c in RESULT_COLUMNS)
    return sql.SQL("SELECT {cols}, {score}").format(cols=cols, score=score_sql)


def keyword_search(
    conn: psycopg.Connection, query: str, filters: Filters | None = None, limit: int = 20,
    match_any: bool = False,
) -> list[dict]:
    filters = filters or Filters()
    q = _any_words(query) if match_any else query
    stmt = sql.SQL(
        "{select} FROM passages p, websearch_to_tsquery('english', %(q)s) q "
        "WHERE p.tsv @@ q AND {where} ORDER BY score DESC, p.id LIMIT %(limit)s"
    ).format(
        select=_select_results(sql.SQL("ts_rank_cd(p.tsv, q) AS score")),
        where=filters.where(),
    )
    return conn.execute(stmt, {"q": q, "limit": limit}).fetchall()


def phrase_matches(
    conn: psycopg.Connection, terms: list[str], filters: Filters | None = None, limit: int = 50
) -> list[dict]:
    """Passages containing any exact term or phrase. These are always kept, so a passage
    naming AI directly is never dropped by the ranking."""
    if not terms:
        return []
    filters = filters or Filters()
    stmt = sql.SQL(
        "WITH q AS (SELECT {tsq} AS q) "
        "{select} FROM passages p, q WHERE p.tsv @@ q.q AND {where} "
        "ORDER BY score DESC, p.position LIMIT %(limit)s"
    ).format(
        tsq=sql.SQL(" || ").join(
            sql.SQL("phraseto_tsquery('english', {})").format(sql.Literal(t)) for t in terms
        ),
        select=_select_results(sql.SQL("ts_rank_cd(p.tsv, q.q) AS score")),
        where=filters.where(),
    )
    return conn.execute(stmt, {"limit": limit}).fetchall()


def pattern_matches(
    conn: psycopg.Connection, patterns: list[str], filters: Filters | None = None, limit: int = 200
) -> list[dict]:
    """Passages matching every pattern (PostgreSQL regexes, case-insensitive), in document
    order, newest first. Used to read every candidate for a measurement, not to rank."""
    if not patterns:
        return []
    filters = filters or Filters()
    matches = sql.SQL(" AND ").join(sql.SQL("p.text ~* {}").format(sql.Literal(p)) for p in patterns)
    stmt = sql.SQL(
        "{select} FROM passages p WHERE {matches} AND {where} "
        "ORDER BY p.fiscal_period DESC NULLS LAST, p.document_id, p.position LIMIT {limit}"
    ).format(select=_select_results(sql.SQL("0.0::float AS score")), matches=matches, where=filters.where(),
             limit=sql.Literal(int(limit)))
    return conn.execute(stmt).fetchall()  # no parameters, so a % in a pattern isn't a placeholder


def _set_vector_search(conn: psycopg.Connection) -> None:
    # Filtered HNSW searches keep scanning until they have a full page.
    conn.execute("SET LOCAL hnsw.ef_search = 100")
    conn.execute("SET LOCAL hnsw.iterative_scan = 'relaxed_order'")


def vector_search(
    conn: psycopg.Connection, vector: np.ndarray, filters: Filters | None = None, limit: int = 20
) -> list[dict]:
    filters = filters or Filters()
    with conn.transaction():
        _set_vector_search(conn)
        stmt = sql.SQL(
            "SELECT * FROM ({select} FROM passages p WHERE p.embedding IS NOT NULL AND {where} "
            "ORDER BY p.embedding <=> %(v)s LIMIT %(limit)s) s ORDER BY score DESC"
        ).format(
            select=_select_results(sql.SQL("1 - (p.embedding <=> %(v)s) AS score")),
            where=filters.where(),
        )
        return conn.execute(stmt, {"v": np.asarray(vector, dtype=np.float32), "limit": limit}).fetchall()


def hybrid_search(
    conn: psycopg.Connection,
    query: str,
    vector: np.ndarray | None,
    filters: Filters | None = None,
    limit: int = 20,
    pool: int = 60,
    match_any: bool = True,
) -> list[dict]:
    """Keyword and semantic search in one query, merged with RRF. Without a vector (the
    embedding API is unreachable) this is keyword search alone. Each result carries its
    `score`, `kw_rank` and `vec_rank`."""
    filters = filters or Filters()
    q = _any_words(query) if match_any else query
    if vector is None:
        rows = keyword_search(conn, query, filters, limit, match_any=match_any)
        for i, r in enumerate(rows, 1):
            r.update(kw_rank=i, vec_rank=None)
        return rows
    where = filters.where()
    stmt = sql.SQL(
        """
        WITH kw AS (
            SELECT p.id, row_number() OVER (ORDER BY ts_rank_cd(p.tsv, q) DESC, p.id) AS r
            FROM passages p, websearch_to_tsquery('english', %(q)s) q
            WHERE p.tsv @@ q AND {where}
            ORDER BY ts_rank_cd(p.tsv, q) DESC, p.id
            LIMIT %(pool)s
        ),
        vec AS (
            SELECT id, row_number() OVER (ORDER BY d, id) AS r
            FROM (
                SELECT p.id, p.embedding <=> %(v)s AS d
                FROM passages p
                WHERE p.embedding IS NOT NULL AND {where}
                ORDER BY p.embedding <=> %(v)s
                LIMIT %(pool)s
            ) s
        ),
        fused AS (
            SELECT id, sum(1.0 / (%(k)s + r)) AS score,
                   min(r) FILTER (WHERE src = 'kw') AS kw_rank,
                   min(r) FILTER (WHERE src = 'vec') AS vec_rank
            FROM (SELECT id, r, 'kw' AS src FROM kw UNION ALL SELECT id, r, 'vec' FROM vec) u
            GROUP BY id
        )
        {select}, f.kw_rank, f.vec_rank
        FROM fused f JOIN passages p USING (id)
        ORDER BY f.score DESC, p.id
        LIMIT %(limit)s
        """
    ).format(where=where, select=_select_results(sql.SQL("f.score::float AS score")))
    params = {
        "q": q, "v": np.asarray(vector, dtype=np.float32), "pool": pool, "k": RRF_K, "limit": limit,
    }
    with conn.transaction():
        _set_vector_search(conn)
        return conn.execute(stmt, params).fetchall()
