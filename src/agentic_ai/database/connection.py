"""Postgres connections and the migration runner.

Every module that touches the database gets its connection from here. Connections return
rows as dicts and know the pgvector `vector` type, so NumPy arrays can be sent as vectors.
"""

import logging
import os
from contextlib import contextmanager
from pathlib import Path

import psycopg
from psycopg.rows import dict_row

from agentic_ai.config import load_dotenv_once

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"

log = logging.getLogger("agentic_ai.database")
_pool = None


class DatabaseNotConfigured(RuntimeError):
    """DATABASE_URL isn't set."""


def database_url() -> str:
    load_dotenv_once()
    url = os.getenv("DATABASE_URL")
    if not url:
        raise DatabaseNotConfigured("DATABASE_URL is not set in .env.")
    return url


def _register_vector(conn: psycopg.Connection) -> None:
    """Teach the connection the `vector` type, if the extension exists yet."""
    from pgvector.psycopg import register_vector

    try:
        register_vector(conn)
    except psycopg.ProgrammingError:  # before migration 001 creates the extension
        pass


def connect(url: str | None = None, autocommit: bool = False) -> psycopg.Connection:
    conn = psycopg.connect(url or database_url(), row_factory=dict_row, autocommit=autocommit)
    _register_vector(conn)
    return conn


def get_pool(url: str | None = None):
    """A shared connection pool, for the API and the worker."""
    global _pool
    if _pool is None:
        from psycopg_pool import ConnectionPool

        _pool = ConnectionPool(
            url or database_url(),
            min_size=1,
            max_size=8,
            kwargs={"row_factory": dict_row},
            configure=_register_vector,
            open=True,
        )
    return _pool


def close_pool() -> None:
    global _pool
    if _pool is not None:
        _pool.close()
        _pool = None


@contextmanager
def pooled():
    """A connection from the shared pool, committed on success and rolled back on error."""
    with get_pool().connection() as conn:
        yield conn


def migration_files() -> list[Path]:
    return sorted(MIGRATIONS_DIR.glob("[0-9][0-9][0-9]_*.sql"))


def run_migrations(conn: psycopg.Connection) -> list[str]:
    """Apply any migration file not yet recorded in schema_migrations, each in its own
    transaction, so a failed file leaves nothing half-applied. Returns the files applied."""
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_migrations ("
        " name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
    )
    conn.commit()
    applied = {row["name"] for row in conn.execute("SELECT name FROM schema_migrations")}
    conn.commit()
    done = []
    for path in migration_files():
        if path.name in applied:
            continue
        with conn.transaction():
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (path.name,))
        log.info("Applied migration %s", path.name)
        done.append(path.name)
    _register_vector(conn)
    return done


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    with connect() as conn:
        done = run_migrations(conn)
    log.info("Migrations applied: %s", ", ".join(done) if done else "none (up to date)")


if __name__ == "__main__":
    main()
