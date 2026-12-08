"""The review queue and review decisions. Every decision is saved on the reviewed row and
recorded in `reviews` with the values before and after. Decisions that follow from another one
(the same decision for identical quotes, the disclosures of an initiative card, the rest of a
bulk action) are recorded as its follow-ons, so one undo reverses them all. Reviewing KPI
evidence recalculates that company's KPI straight away, because the values come from code."""

import psycopg
from fastapi import APIRouter, Depends, HTTPException, Query

from agentic_ai.api.deps import get_conn
from agentic_ai.api.schemas import BulkDecision, QueueResponse, ReviewDecision, ReviewResult
from agentic_ai.config import cached_config
from agentic_ai.database import assessments, initiatives, measurements, reviews, runs
from agentic_ai.database import disclosures as ddb

router = APIRouter(prefix="/api/reviews", tags=["reviews"])


@router.get("/queue", response_model=QueueResponse)
def review_queue(kind: str | None = None, ticker: str | None = None, problem: str | None = None,
                 limit: int = Query(50, le=500), conn: psycopg.Connection = Depends(get_conn)):
    below = cached_config("extraction")["stages"]["link"].get("review_below", 0.7)
    items = reviews.queue(conn, kind, ticker and ticker.upper(), limit, below, problem or None)
    return {"items": items, "counts": reviews.queue_counts(conn), "problems": reviews.problems(conn, below)}


@router.get("/recent")
def recent_decisions(limit: int = Query(20, le=100), conn: psycopg.Connection = Depends(get_conn)) -> list[dict]:
    return [dict(r) for r in reviews.recent(conn, limit)]


@router.get("/history/{target_type}/{target_key}")
def review_history(target_type: str, target_key: str, conn: psycopg.Connection = Depends(get_conn)) -> list[dict]:
    return [dict(r) for r in reviews.history(conn, target_type, target_key)]


def _recalculate(conn: psycopg.Connection, kpi_id: str, ticker: str) -> None:
    from agentic_ai.kpis import calculate, definitions

    run_id = runs.start_run(conn, "kpis", tickers=[ticker])
    calculate.calculate(conn, definitions.load(kpi_id), ticker, run_id)
    runs.finish_run(conn, run_id)


def _disclosure(conn, d: ReviewDecision):
    if d.decision not in ("approved", "edited", "rejected"):
        raise HTTPException(400, "Disclosures can be approved, edited or rejected")
    before = ddb.apply_review(conn, int(d.target_key), d.decision, d.edits)
    follow = []
    if cached_config("extraction").get("repeats", {}).get("copy_reviews", True):
        # The same decision for every unreviewed copy of the identical quote.
        for copy in ddb.unreviewed_copies(conn, int(d.target_key)):
            copy_before = ddb.apply_review(conn, copy["id"], d.decision, d.edits)
            ddb.mark_copied(conn, copy["id"], int(d.target_key))
            follow.append(("disclosure", copy["id"], d.decision, copy_before, ddb.get(conn, copy["id"]),
                           f"Same text as disclosure #{d.target_key}"))
    return before, ddb.get(conn, int(d.target_key)), follow


def _link(conn, d: ReviewDecision):
    key = int(d.target_key)
    before = ddb.get(conn, key)
    if before is None:
        raise KeyError(key)
    if d.decision == "approved":
        ddb.set_link(conn, key, before["initiative_id"], before["link_confidence"], "confirmed")
    elif d.decision == "rejected":
        ddb.set_link(conn, key, None, None, "rejected")
    elif d.decision == "edited":
        target = d.edits.get("initiative_id")
        if not target:
            raise HTTPException(400, "Editing a link needs edits.initiative_id")
        ddb.set_link(conn, key, initiatives.resolve(conn, int(target)), 1.0, "confirmed")
    else:
        raise HTTPException(400, "Links can be approved, edited or rejected")
    return before, ddb.get(conn, key), []


def _initiative(conn, d: ReviewDecision):
    """An initiative card. Approving confirms the initiative; rejecting rejects it. The card's
    disclosures follow: those listed in edits.disclosure_ids (all of them when the list is left
    out) get the same decision and their links confirmed; the others are unlinked, because the
    reviewer said they don't belong to this initiative."""
    key = int(d.target_key)
    before = initiatives.get(conn, key)
    if before is None:
        raise KeyError(key)
    follow = []
    if d.decision in ("approved", "edited", "rejected"):
        status = "rejected" if d.decision == "rejected" else "confirmed"
        initiatives.set_review(conn, key, status, d.edits.get("name") if status == "confirmed" else None)
        linked = ddb.linked_to(conn, initiatives.merged_ids(conn, key))
        chosen = d.edits.get("disclosure_ids")
        chosen = {int(i) for i in chosen} if chosen is not None else {r["id"] for r in linked}
        verdict = "rejected" if d.decision == "rejected" else "approved"
        for r in linked:
            if r["id"] in chosen:
                if d.decision != "rejected":
                    ddb.set_link(conn, r["id"], r["initiative_id"], r["link_confidence"], "confirmed")
                if r["review_status"] == "unreviewed":
                    ddb.apply_review(conn, r["id"], verdict, None)
                note = f"Decided with initiative card #{key}"
                follow.append(("disclosure", r["id"], verdict, r, ddb.get(conn, r["id"]), note))
            else:
                ddb.set_link(conn, r["id"], None, None, "rejected")
                follow.append(("link", r["id"], "rejected", r, ddb.get(conn, r["id"]),
                               f"Doesn't belong to initiative card #{key}"))
    elif d.decision == "merged":
        into = d.edits.get("into")
        if not into:
            raise HTTPException(400, "Merging needs edits.into")
        initiatives.merge(conn, key, int(into))
    elif d.decision == "unmerged":
        initiatives.unmerge(conn, key)
    return before, initiatives.get(conn, key), follow


def _criterion(conn, d: ReviewDecision):
    key = int(d.target_key)
    score = d.edits.get("score")
    if d.decision == "edited" and score not in (0, 0.5, 1, "0", "0.5", "1"):
        raise HTTPException(400, "Editing a criterion score needs edits.score of 0, 0.5 or 1")
    if d.decision not in ("approved", "edited", "rejected"):
        raise HTTPException(400, "Criterion scores can be approved, edited or rejected")
    before = assessments.apply_review(conn, key, d.decision, float(score) if score is not None else None)
    _recalculate(conn, before["kpi_id"], before["ticker"])
    return before, assessments.get(conn, key), []


def _measurement(conn, d: ReviewDecision):
    key = int(d.target_key)
    if d.decision not in ("approved", "edited", "rejected"):
        raise HTTPException(400, "Time measurements can be approved, edited or rejected")
    before = measurements.apply_review(conn, key, d.decision, d.edits)
    _recalculate(conn, before["kpi_id"], before["ticker"])
    return before, measurements.get(conn, key), []


def _target_outcome(conn, d: ReviewDecision):
    key = int(d.target_key)
    before = conn.execute("SELECT * FROM target_outcomes WHERE id = %s", (key,)).fetchone()
    if before is None:
        raise KeyError(key)
    status = {"approved": "confirmed", "rejected": "rejected"}.get(d.decision)
    if not status:
        raise HTTPException(400, "Target-outcome pairs can be approved or rejected")
    conn.execute("UPDATE target_outcomes SET review_status = %s WHERE id = %s", (status, key))
    return before, conn.execute("SELECT * FROM target_outcomes WHERE id = %s", (key,)).fetchone(), []


HANDLERS = {"disclosure": _disclosure, "link": _link, "initiative": _initiative,
            "criterion_score": _criterion, "time_measurement": _measurement,
            "target_outcome": _target_outcome}


def _apply(conn: psycopg.Connection, d: ReviewDecision, parent_review_id: int | None = None) -> int:
    """Apply one decision and its follow-ons; returns the review id. Doesn't commit."""
    before, after, follow = HANDLERS[d.target_type](conn, d)
    review_id = reviews.record(conn, d.target_type, d.target_key, d.decision, before, after, d.note,
                               parent_review_id)
    for target_type, key, decision, f_before, f_after, note in follow:
        reviews.record(conn, target_type, key, decision, f_before, f_after, note, review_id)
    return review_id


def _run(conn: psycopg.Connection, fn):
    try:
        result = fn()
    except KeyError as e:
        conn.rollback()
        raise HTTPException(404, f"Not found: {e}") from e
    except ValueError as e:
        conn.rollback()
        raise HTTPException(400, str(e)) from e
    conn.commit()
    return result


@router.post("", response_model=ReviewResult)
def record_review(decision: ReviewDecision, conn: psycopg.Connection = Depends(get_conn)):
    review_id = _run(conn, lambda: _apply(conn, decision))
    return {"review_id": review_id, "target_type": decision.target_type,
            "target_key": decision.target_key, "decision": decision.decision}


@router.post("/bulk")
def record_bulk(bulk: BulkDecision, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    """One decision for many queue items. The first item's review is the parent of the rest,
    so the whole action can be undone at once."""
    def go():
        parent = None
        for item in bulk.items:
            d = ReviewDecision(target_type=item.target_type, target_key=item.target_key,
                               decision=bulk.decision, note=bulk.note or f"Bulk action on {len(bulk.items)} items")
            review_id = _apply(conn, d, parent)
            parent = parent or review_id
        return parent
    parent = _run(conn, go)
    return {"review_id": parent, "items": len(bulk.items), "decision": bulk.decision}


@router.post("/{review_id}/undo")
def undo_review(review_id: int, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    """Reverse a decision and its follow-ons. KPIs touched by the decision are recalculated."""
    def go():
        undone = reviews.undo(conn, review_id)
        for r in undone:
            if r["target_type"] in ("criterion_score", "time_measurement"):
                row = (r["before_json"] or {})
                if row.get("kpi_id") and row.get("ticker"):
                    _recalculate(conn, row["kpi_id"], row["ticker"])
        return len(undone)
    count = _run(conn, go)
    return {"review_id": review_id, "undone": count}
