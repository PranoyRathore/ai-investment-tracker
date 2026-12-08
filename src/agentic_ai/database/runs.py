"""Pipeline runs, saved LLM answers, stage progress and daily API usage."""

from datetime import datetime
from zoneinfo import ZoneInfo

import psycopg
from psycopg.types.json import Jsonb

PACIFIC = ZoneInfo("America/Los_Angeles")  # Google's daily quotas reset at midnight Pacific


def start_run(
    conn: psycopg.Connection, stage: str, model: str | None = None,
    prompt_version: str | None = None, tickers: list[str] | None = None,
) -> int:
    row = conn.execute(
        "INSERT INTO pipeline_runs (stage, model, prompt_version, tickers) "
        "VALUES (%s, %s, %s, %s) RETURNING id",
        (stage, model, prompt_version, tickers),
    ).fetchone()
    conn.commit()
    return row["id"]


def add_usage(
    conn: psycopg.Connection, run_id: int, input_tokens: int = 0, output_tokens: int = 0,
    llm_calls: int = 0, cached_calls: int = 0,
) -> None:
    conn.execute(
        "UPDATE pipeline_runs SET input_tokens = input_tokens + %s, "
        "output_tokens = output_tokens + %s, llm_calls = llm_calls + %s, "
        "cached_calls = cached_calls + %s WHERE id = %s",
        (input_tokens, output_tokens, llm_calls, cached_calls, run_id),
    )


def finish_run(conn: psycopg.Connection, run_id: int, error: str | None = None) -> None:
    conn.execute(
        "UPDATE pipeline_runs SET finished_at = now(), status = %s, error = %s WHERE id = %s",
        ("failed" if error else "done", error, run_id),
    )
    conn.commit()


def get_run(conn: psycopg.Connection, run_id: int) -> dict | None:
    return conn.execute("SELECT * FROM pipeline_runs WHERE id = %s", (run_id,)).fetchone()


def recent_runs(conn: psycopg.Connection, limit: int = 20) -> list[dict]:
    return conn.execute(
        "SELECT * FROM pipeline_runs ORDER BY id DESC LIMIT %s", (limit,)
    ).fetchall()


# --- saved LLM answers -----------------------------------------------------------------


def cached_answer(conn: psycopg.Connection, cache_key: str) -> dict | None:
    row = conn.execute(
        "SELECT output_json FROM extraction_results WHERE cache_key = %s", (cache_key,)
    ).fetchone()
    return row["output_json"] if row else None


def save_answer(
    conn: psycopg.Connection, cache_key: str, stage: str, text_hash: str, model: str,
    prompt_version: str, output: dict, input_tokens: int, output_tokens: int, run_id: int | None,
) -> None:
    conn.execute(
        "INSERT INTO extraction_results (cache_key, stage, text_hash, model, prompt_version, "
        "output_json, input_tokens, output_tokens, run_id) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s) ON CONFLICT (cache_key) DO NOTHING",
        (cache_key, stage, text_hash, model, prompt_version, Jsonb(output), input_tokens,
         output_tokens, run_id),
    )


# --- stage progress ----------------------------------------------------------------------


def stage_done(conn: psycopg.Connection, document_id: int, stage: str, version_key: str) -> bool:
    row = conn.execute(
        "SELECT version_key FROM stage_progress WHERE document_id = %s AND stage = %s",
        (document_id, stage),
    ).fetchone()
    return bool(row) and row["version_key"] == version_key


def mark_stage_done(
    conn: psycopg.Connection, document_id: int, stage: str, version_key: str, run_id: int
) -> None:
    conn.execute(
        "INSERT INTO stage_progress (document_id, stage, version_key, run_id) "
        "VALUES (%s, %s, %s, %s) ON CONFLICT (document_id, stage) DO UPDATE SET "
        "version_key = EXCLUDED.version_key, run_id = EXCLUDED.run_id, finished_at = now()",
        (document_id, stage, version_key, run_id),
    )


# --- daily API usage ---------------------------------------------------------------------


def pacific_today() -> datetime.date:
    return datetime.now(PACIFIC).date()


def usage_today(conn: psycopg.Connection, kind: str) -> int:
    row = conn.execute(
        "SELECT count FROM api_usage WHERE day = %s AND kind = %s", (pacific_today(), kind)
    ).fetchone()
    return row["count"] if row else 0


def count_usage(conn: psycopg.Connection, kind: str, n: int) -> None:
    conn.execute(
        "INSERT INTO api_usage (day, kind, count) VALUES (%s, %s, %s) "
        "ON CONFLICT (day, kind) DO UPDATE SET count = api_usage.count + EXCLUDED.count",
        (pacific_today(), kind, n),
    )
