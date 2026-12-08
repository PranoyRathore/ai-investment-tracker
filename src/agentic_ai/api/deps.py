"""Shared dependencies for the routers: a database connection per request, and configs."""

from collections.abc import Iterator

import psycopg

from agentic_ai.database.connection import get_pool


def get_conn() -> Iterator[psycopg.Connection]:
    """A pooled connection. Reads need no commit; write routes commit explicitly."""
    with get_pool().connection() as conn:
        yield conn
