"""The eval database: a separate Postgres database holding copies of the documents and
passages (with their vectors) of the companies the evals use. The pipeline runs there, so an
eval never changes the real data. Its own LLM answer cache means a rerun with no changes
makes no new calls.
"""

import logging

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo

from agentic_ai.config import company_details
from agentic_ai.database import connection

log = logging.getLogger("agentic_ai.evals")


def eval_url() -> str:
    info = conninfo_to_dict(connection.database_url())
    info["dbname"] = f"{info['dbname']}_eval"
    return make_conninfo(**info)


def _dbname(url: str) -> str:
    return conninfo_to_dict(url)["dbname"]


def _columns(conn: psycopg.Connection, table: str) -> list[str]:
    """Columns that can be copied (generated columns, such as the search vector, can't)."""
    return [r["column_name"] for r in conn.execute(
        "SELECT column_name FROM information_schema.columns WHERE table_name = %s "
        "AND is_generated = 'NEVER' AND generation_expression IS NULL ORDER BY ordinal_position", (table,))]


def _copy(src: psycopg.Connection, dst: psycopg.Connection, table: str, ticker: str) -> int:
    cols = _columns(src, table)
    col_sql = sql.SQL(", ").join(map(sql.Identifier, cols))
    out_q = sql.SQL("COPY (SELECT {} FROM {} WHERE ticker = {}) TO STDOUT (FORMAT BINARY)").format(
        col_sql, sql.Identifier(table), sql.Literal(ticker))
    in_q = sql.SQL("COPY {} ({}) FROM STDIN (FORMAT BINARY)").format(sql.Identifier(table), col_sql)
    with src.cursor() as cur_out, dst.cursor() as cur_in:
        with cur_out.copy(out_q) as copy_out, cur_in.copy(in_q) as copy_in:
            for data in copy_out:
                copy_in.write(data)
    return dst.execute(sql.SQL("SELECT count(*) AS n FROM {} WHERE ticker = %s").format(sql.Identifier(table)),
                       (ticker,)).fetchone()["n"]


def ensure(tickers: list[str], refresh: bool = False) -> str:
    """Create the eval database if needed and make sure it holds every document and passage of
    these companies. Returns its connection URL."""
    url = eval_url()
    name = _dbname(url)
    with connection.connect(autocommit=True) as admin:
        exists = admin.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone()
        if exists and refresh:
            admin.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(name)))
            exists = None
        if not exists:
            admin.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
            log.info("created eval database %s", name)
    with connection.connect() as src, connection.connect(url) as dst:
        connection.run_migrations(dst)
        details = company_details()
        companies = src.execute("SELECT ticker, cik, name FROM companies").fetchall()
        with dst.cursor() as cur:
            cur.executemany("INSERT INTO companies (ticker, cik, name) VALUES (%s, %s, %s) ON CONFLICT DO NOTHING",
                            [(c["ticker"], c["cik"], details.get(c["ticker"], {}).get("name", c["name"])) for c in companies])
        for ticker in tickers:
            want = src.execute("SELECT count(*) AS n FROM passages WHERE ticker = %s", (ticker,)).fetchone()["n"]
            have = dst.execute("SELECT count(*) AS n FROM passages WHERE ticker = %s", (ticker,)).fetchone()["n"]
            if have == want and want:
                continue
            if have:
                raise RuntimeError(f"The eval database has a partial copy of {ticker}; rerun with --refresh-db")
            docs = _copy(src, dst, "documents", ticker)
            rows = _copy(src, dst, "passages", ticker)
            log.info("copied %s into the eval database: %d documents, %d passages", ticker, docs, rows)
        dst.execute("SELECT setval(pg_get_serial_sequence('documents', 'id'), "
                    "greatest((SELECT max(id) FROM documents), 1))")
        dst.commit()
    return url
