"""Initiatives, their status history and target-outcome pairs."""

import numpy as np
import psycopg


def create(conn: psycopg.Connection, ticker: str, name: str, description: str | None,
           business_function: str | None, scope: str | None, run_id: int | None,
           embedding: np.ndarray | None = None, embedding_model: str | None = None) -> int:
    return conn.execute(
        "INSERT INTO initiatives (ticker, name, description, business_function, scope, run_id, embedding, "
        "embedding_model) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id",
        (ticker, name, description, business_function, scope, run_id,
         None if embedding is None else np.asarray(embedding, dtype=np.float32),
         None if embedding is None else embedding_model),
    ).fetchone()["id"]


def get(conn: psycopg.Connection, initiative_id: int) -> dict | None:
    return conn.execute(
        "SELECT i.*, c.name AS company FROM initiatives i JOIN companies c USING (ticker) "
        "WHERE i.id = %s", (initiative_id,)
    ).fetchone()


def active_for_company(conn: psycopg.Connection, ticker: str) -> list[dict]:
    """Initiatives that can receive links: not merged away and not rejected."""
    return conn.execute(
        "SELECT id, ticker, name, description, aliases, business_function, scope, embedding, embedding_model "
        "FROM initiatives WHERE ticker = %s AND merged_into_id IS NULL "
        "AND review_status <> 'rejected' ORDER BY id",
        (ticker,),
    ).fetchall()


def add_alias(conn: psycopg.Connection, initiative_id: int, alias: str) -> None:
    conn.execute(
        "UPDATE initiatives SET aliases = array_append(aliases, %s) "
        "WHERE id = %s AND NOT (%s = ANY(aliases)) AND lower(name) <> lower(%s)",
        (alias, initiative_id, alias, alias),
    )


def set_embedding(conn: psycopg.Connection, initiative_id: int, embedding: np.ndarray, model: str) -> None:
    conn.execute("UPDATE initiatives SET embedding = %s, embedding_model = %s WHERE id = %s",
                 (np.asarray(embedding, dtype=np.float32), model, initiative_id))


def resolve(conn: psycopg.Connection, initiative_id: int) -> int:
    """Follow merges to the initiative that now holds this one's disclosures."""
    seen = set()
    while initiative_id not in seen:
        seen.add(initiative_id)
        row = conn.execute("SELECT merged_into_id FROM initiatives WHERE id = %s",
                           (initiative_id,)).fetchone()
        if not row or row["merged_into_id"] is None:
            return initiative_id
        initiative_id = row["merged_into_id"]
    return initiative_id


def merge(conn: psycopg.Connection, source_id: int, target_id: int) -> None:
    """Merge one initiative into another. It is reversible: the source keeps its row, and
    unmerge() moves back the disclosures that came from it."""
    target_id = resolve(conn, target_id)
    if source_id == target_id:
        raise ValueError("An initiative can't be merged into itself")
    src = get(conn, source_id)
    conn.execute("UPDATE initiatives SET merged_into_id = %s WHERE id = %s", (target_id, source_id))
    add_alias(conn, target_id, src["name"])


def unmerge(conn: psycopg.Connection, source_id: int) -> None:
    conn.execute("UPDATE initiatives SET merged_into_id = NULL WHERE id = %s", (source_id,))


def merged_ids(conn: psycopg.Connection, initiative_id: int) -> list[int]:
    """The initiative and every initiative merged into it, directly or indirectly."""
    rows = conn.execute(
        """
        WITH RECURSIVE tree AS (
            SELECT id FROM initiatives WHERE id = %s
            UNION ALL
            SELECT i.id FROM initiatives i JOIN tree t ON i.merged_into_id = t.id
        ) SELECT id FROM tree
        """,
        (initiative_id,),
    ).fetchall()
    return [r["id"] for r in rows]


def set_review(conn: psycopg.Connection, initiative_id: int, status: str, name: str | None = None) -> None:
    if name:
        conn.execute("UPDATE initiatives SET review_status = %s, name = %s WHERE id = %s",
                     (status, name, initiative_id))
    else:
        conn.execute("UPDATE initiatives SET review_status = %s WHERE id = %s", (status, initiative_id))


def list_for_company(conn: psycopg.Connection, ticker: str) -> list[dict]:
    """Every visible initiative with its disclosure count and first and last mention."""
    return conn.execute(
        """
        SELECT i.id, i.name, i.description, i.business_function, i.scope, i.aliases,
               i.review_status, count(d.id) AS disclosures,
               min(d.fiscal_period) AS first_period, max(d.fiscal_period) AS last_period
        FROM initiatives i
        LEFT JOIN visible_disclosures d ON d.initiative_id = i.id
        WHERE i.ticker = %s AND i.merged_into_id IS NULL AND i.review_status <> 'rejected'
        GROUP BY i.id ORDER BY min(d.fiscal_period) NULLS LAST, i.id
        """,
        (ticker,),
    ).fetchall()


# --- status events -----------------------------------------------------------------------


def replace_events(conn: psycopg.Connection, initiative_id: int, events: list[dict], run_id: int) -> None:
    conn.execute("DELETE FROM initiative_status_events WHERE initiative_id = %s", (initiative_id,))
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO initiative_status_events (initiative_id, status, fiscal_period, "
            "disclosure_id, run_id) VALUES (%s, %s, %s, %s, %s)",
            [(initiative_id, e["status"], e["fiscal_period"], e["disclosure_id"], run_id) for e in events],
        )


def events_for(conn: psycopg.Connection, initiative_ids: list[int]) -> list[dict]:
    return conn.execute(
        "SELECT e.*, d.exact_quote, d.summary FROM initiative_status_events e "
        "JOIN disclosures d ON d.id = e.disclosure_id WHERE e.initiative_id = ANY(%s) "
        "ORDER BY e.fiscal_period, e.id",
        (initiative_ids,),
    ).fetchall()


def replace_target_outcomes(conn: psycopg.Connection, ticker: str, pairs: list[dict], run_id: int) -> None:
    """Replace the proposed pairs for a company; reviewed pairs are kept."""
    conn.execute(
        "DELETE FROM target_outcomes t USING disclosures d WHERE d.id = t.target_disclosure_id "
        "AND d.ticker = %s AND t.review_status = 'proposed'",
        (ticker,),
    )
    with conn.cursor() as cur:
        cur.executemany(
            "INSERT INTO target_outcomes (target_disclosure_id, outcome_disclosure_id, confidence, run_id) "
            "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            [(p["target"], p["outcome"], p["confidence"], run_id) for p in pairs],
        )


def target_outcomes_for(conn: psycopg.Connection, disclosure_ids: list[int]) -> list[dict]:
    return conn.execute(
        "SELECT t.*, td.exact_quote AS target_quote, td.fiscal_period AS target_period, "
        "od.exact_quote AS outcome_quote, od.fiscal_period AS outcome_period "
        "FROM target_outcomes t JOIN disclosures td ON td.id = t.target_disclosure_id "
        "JOIN disclosures od ON od.id = t.outcome_disclosure_id "
        "WHERE t.review_status <> 'rejected' AND (t.target_disclosure_id = ANY(%s) "
        "OR t.outcome_disclosure_id = ANY(%s)) ORDER BY td.fiscal_period",
        (disclosure_ids, disclosure_ids),
    ).fetchall()
