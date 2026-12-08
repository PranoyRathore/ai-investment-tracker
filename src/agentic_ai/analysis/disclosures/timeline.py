"""Status history and silence flags (disclosure flow, stage 9).

Status events come from the linked disclosures, and every event points to the disclosure
that supports it. `gone_quiet` and `insufficient_data` are never stored: they are worked out
when read, from the quarters that have documents, so a newly arrived document can change them.
"""

import logging
import re

import psycopg

from agentic_ai.analysis.verify import normalize
from agentic_ai.database import disclosures as ddb
from agentic_ai.database import documents
from agentic_ai.database import initiatives as idb

log = logging.getLogger("agentic_ai.analysis")
STAGE = "timeline"
MAIN_PATH = ["announced", "pilot", "rollout", "scaled", "outcome_reported"]


def next_quarter(period: str) -> str:
    year, q = int(period[:4]), int(period[-1])
    return f"{year + 1}Q1" if q == 4 else f"{year}Q{q + 1}"


def quarters_between(after: str, until: str) -> list[str]:
    """Quarters strictly after `after`, up to and including `until`."""
    out, p = [], next_quarter(after)
    while p <= until:
        out.append(p)
        p = next_quarter(p)
    return out


def build_events(items: list[dict]) -> list[dict]:
    """Status events from an initiative's disclosures (oldest first). The first mention is
    `announced` unless it shows a later stage. Each status is recorded the first time it
    appears, and `paused_or_ended` can occur at any point."""
    events, reached = [], -1  # furthest point reached on the main path
    for i, d in enumerate(items):
        if not d.get("fiscal_period"):
            continue
        stage = d.get("initiative_stage")
        if stage is None and d.get("disclosure_type") == "outcome":
            stage = "outcome_reported"
        if stage is None and i == 0:
            stage = "announced"
        if stage is None:
            continue
        if stage == "paused_or_ended":
            if not events or events[-1]["status"] != "paused_or_ended":
                events.append({"status": stage, "fiscal_period": d["fiscal_period"], "disclosure_id": d["id"]})
            continue
        index = MAIN_PATH.index(stage)
        resumed = bool(events) and events[-1]["status"] == "paused_or_ended"
        if index <= reached and not resumed:
            continue  # a later mention of an earlier stage isn't a step back
        reached = max(reached, index)
        events.append({"status": stage, "fiscal_period": d["fiscal_period"], "disclosure_id": d["id"]})
    return events


def mention_periods(items: list[dict], repeats_reset_clock: bool) -> list[str]:
    """Quarters with a mention. A paragraph copied word for word from an earlier document
    doesn't count as a fresh mention unless configured to."""
    seen_quotes, periods = set(), []
    for d in items:
        if not d.get("fiscal_period"):
            continue
        key = normalize(d["exact_quote"])
        if key in seen_quotes and not repeats_reset_clock:
            continue
        seen_quotes.add(key)
        periods.append(d["fiscal_period"])
    return sorted(set(periods))


def covered(row: dict, rule: str) -> bool:
    if rule == "filing_or_call":
        return bool(row["has_filing"] or row["has_call"])
    return bool(row["has_filing"] and row["has_call"])


def current_status(events: list[dict], mentions: list[str], coverage: dict[str, dict],
                   latest_period: str | None, quiet_quarters: int = 4,
                   rule: str = "filing_and_call") -> dict:
    """The status to show now: the last event's status, `gone_quiet` after `quiet_quarters`
    covered quarters with no mention, or `insufficient_data` when quarters since the last
    mention lack the documents to tell."""
    status = events[-1]["status"] if events else None
    if not mentions or not latest_period:
        return {"status": status, "quiet_since": None, "covered_after": 0}
    last = mentions[-1]
    after = quarters_between(last, latest_period)
    covered_after = [p for p in after if p in coverage and covered(coverage[p], rule)]
    if status == "paused_or_ended":
        return {"status": status, "quiet_since": None, "covered_after": len(covered_after)}
    if len(covered_after) >= quiet_quarters:
        return {"status": "gone_quiet", "quiet_since": last, "covered_after": len(covered_after)}
    if len(after) >= quiet_quarters:
        return {"status": "insufficient_data", "quiet_since": last, "covered_after": len(covered_after)}
    return {"status": status, "quiet_since": None, "covered_after": len(covered_after)}


def pair_targets(items: list[dict]) -> list[dict]:
    """Stated targets matched with later outcomes of the same initiative. The same metric
    gives a confident pair; any later outcome gives a weaker one."""
    pairs = []
    targets = [d for d in items if d["disclosure_type"] == "target"]
    outcomes = [d for d in items if d["disclosure_type"] == "outcome"]
    for t in targets:
        later = [o for o in outcomes if (o.get("fiscal_period") or "") > (t.get("fiscal_period") or "")]
        if not later:
            continue
        t_metric = _metric_key(t.get("metric_name"))
        same = [o for o in later if t_metric and _metric_key(o.get("metric_name")) == t_metric]
        if same:
            pairs.append({"target": t["id"], "outcome": same[0]["id"], "confidence": 0.8})
        else:
            pairs.append({"target": t["id"], "outcome": later[0]["id"], "confidence": 0.4})
    return pairs


def _metric_key(name: str | None) -> str:
    return " ".join(re.findall(r"[a-z]+", (name or "").lower()))


def build_company(conn: psycopg.Connection, ticker: str, run_id: int) -> dict:
    events_written, pairs_all = 0, []
    for ini in idb.list_for_company(conn, ticker):
        ids = idb.merged_ids(conn, ini["id"])
        items = [d for i in ids for d in ddb.for_initiative(conn, i)]
        items.sort(key=lambda d: (d.get("fiscal_period") or "", str(d.get("published_on") or ""), d["id"]))
        events = build_events(items)
        idb.replace_events(conn, ini["id"], events, run_id)
        events_written += len(events)
        pairs_all.extend(pair_targets(items))
    idb.replace_target_outcomes(conn, ticker, pairs_all, run_id)
    duplicates = ddb.mark_duplicates(conn, ticker)
    conn.commit()
    return {"ticker": ticker, "events": events_written, "target_pairs": len(pairs_all),
            "duplicates": duplicates}


def company_timeline(conn: psycopg.Connection, ticker: str, timeline_cfg: dict) -> list[dict]:
    """Each initiative with its events and the status to show now (used by the API)."""
    coverage = {r["fiscal_period"]: r for r in documents.coverage(conn, [ticker])}
    latest = max(coverage) if coverage else None
    out = []
    for ini in idb.list_for_company(conn, ticker):
        ids = idb.merged_ids(conn, ini["id"])
        items = [d for i in ids for d in ddb.for_initiative(conn, i)]
        items.sort(key=lambda d: (d.get("fiscal_period") or "", d["id"]))
        events = [dict(e) for e in idb.events_for(conn, [ini["id"]])]
        mentions = mention_periods(items, timeline_cfg.get("repeats_reset_clock", False))
        status = current_status(events, mentions, coverage, latest,
                                timeline_cfg.get("quiet_quarters", 4),
                                timeline_cfg.get("coverage_rule", "filing_and_call"))
        out.append({**{k: ini[k] for k in ("id", "name", "description", "business_function",
                                           "scope", "aliases", "review_status", "disclosures",
                                           "first_period", "last_period")},
                    "events": events, "mentions": mentions, **status})
    return out
