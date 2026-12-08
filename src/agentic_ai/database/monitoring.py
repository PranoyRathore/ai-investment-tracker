"""Production monitoring: how often reviewers agree with the automatic checks, by week.

Every review records the item as it was before the decision, including the judge's or the
check's verdict at that time, so agreement can be read straight from the reviews table. A
rising overturn rate means the data changed or a prompt got worse. Decisions copied
automatically to identical quotes and undone decisions are left out, because no person made
them separately.
"""

import psycopg

HUMAN = "r.undone_at IS NULL AND coalesce(r.note, '') NOT LIKE 'Same text as%%' AND coalesce(r.note, '') NOT LIKE 'Applied automatically%%'"


def agreement(conn: psycopg.Connection, weeks: int = 12) -> list[dict]:
    """One row per ISO week (newest first) with reviewer decisions on judged disclosures,
    checked criterion scores and proposed links."""
    return conn.execute(
        f"""
        WITH d AS (
            SELECT date_trunc('week', r.created_at)::date AS week,
                   r.before_json ->> 'judge_verdict' AS verdict, r.decision
            FROM reviews r WHERE r.target_type = 'disclosure' AND {HUMAN}
              AND r.before_json ->> 'judge_verdict' IS NOT NULL
        ), c AS (
            SELECT date_trunc('week', r.created_at)::date AS week,
                   r.before_json ->> 'check_verdict' AS verdict, r.decision,
                   (r.before_json ->> 'check_score')::real AS check_score,
                   (r.after_json ->> 'reviewed_score')::real AS reviewed_score
            FROM reviews r WHERE r.target_type = 'criterion_score' AND {HUMAN}
              AND r.before_json ->> 'check_verdict' IS NOT NULL
        ), l AS (
            SELECT date_trunc('week', r.created_at)::date AS week, r.decision
            FROM reviews r WHERE r.target_type = 'link' AND {HUMAN}
        ), weeks AS (
            SELECT week FROM d UNION SELECT week FROM c UNION SELECT week FROM l
        )
        SELECT w.week,
               (SELECT count(*) FROM d WHERE d.week = w.week AND d.verdict = 'drop') AS judge_drops_reviewed,
               (SELECT count(*) FROM d WHERE d.week = w.week AND d.verdict = 'drop'
                  AND d.decision IN ('approved', 'edited')) AS judge_drops_overturned,
               (SELECT count(*) FROM d WHERE d.week = w.week AND d.verdict = 'keep') AS judge_keeps_reviewed,
               (SELECT count(*) FROM d WHERE d.week = w.week AND d.verdict = 'keep'
                  AND d.decision = 'rejected') AS judge_keeps_overturned,
               (SELECT count(*) FROM c WHERE c.week = w.week AND c.verdict = 'disagree') AS check_disagreements_reviewed,
               (SELECT count(*) FROM c WHERE c.week = w.week AND c.verdict = 'disagree'
                  AND c.decision = 'edited' AND c.reviewed_score = c.check_score) AS check_disagreements_right,
               (SELECT count(*) FROM c WHERE c.week = w.week AND c.verdict = 'agree') AS check_agreements_reviewed,
               (SELECT count(*) FROM c WHERE c.week = w.week AND c.verdict = 'agree'
                  AND c.decision IN ('edited', 'rejected')) AS check_agreements_overturned,
               (SELECT count(*) FROM l WHERE l.week = w.week AND l.decision IN ('approved', 'edited')) AS links_confirmed,
               (SELECT count(*) FROM l WHERE l.week = w.week AND l.decision = 'rejected') AS links_rejected
        FROM weeks w ORDER BY w.week DESC LIMIT %s
        """,
        (weeks,),
    ).fetchall()


def totals(rows: list[dict]) -> dict:
    keys = [k for k in (rows[0].keys() if rows else []) if k != "week"]
    return {k: sum(r[k] for r in rows) for k in keys}
