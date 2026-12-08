"""Logic that combines several queries for a route."""

import re
from urllib.parse import quote as url_quote

import psycopg

from agentic_ai.analysis import verify
from agentic_ai.analysis.disclosures import timeline
from agentic_ai.analysis.search import same_turn
from agentic_ai.config import cached_config, company_details
from agentic_ai.database import assessments, documents, initiatives, kpis, measurements, passages, runs
from agentic_ai.database import disclosures as ddb
from agentic_ai.ingestion.segment import section_title
from agentic_ai.kpis import definitions


# --- Source panel ------------------------------------------------------------------------


def locate_quote(quote: str, text: str) -> tuple[int, int] | None:
    """Where the quote sits in the passage text, allowing for the same normalization the
    quote check uses (whitespace, dashes, apostrophes)."""
    if not quote:
        return None
    i = text.find(quote)
    if i >= 0:
        return i, i + len(quote)
    words = re.findall(r"\w+", quote)
    if len(words) < 3:
        return None
    # Words in order, with any non-word characters between them.
    pattern = r"\W*".join(re.escape(w) for w in words)
    m = re.search(pattern, text, re.IGNORECASE)
    return (m.start(), m.end()) if m else None


def text_fragment_link(url: str | None, quote: str | None) -> str | None:
    """A sec.gov link that jumps to the quote with a #:~:text= fragment."""
    if not url:
        return None
    if not quote:
        return url
    words = verify.normalize(quote).replace('"', "").split()
    if len(words) > 8:
        fragment = f"{url_quote(' '.join(words[:4]))},{url_quote(' '.join(words[-4:]))}"
    else:
        fragment = url_quote(" ".join(words))
    return f"{url}#:~:text={fragment}"


def source(conn: psycopg.Connection, passage_id: str, quote: str | None = None) -> dict | None:
    p = passages.get(conn, passage_id)
    if p is None:
        return None
    doc = documents.get(conn, p["document_id"])
    company = company_details().get(p["ticker"], {}).get("name", p["ticker"])
    tiers = cached_config("ingestion").get("source_tiers", {})
    nbs = passages.neighbours(conn, p["document_id"], p["position"], 1)
    passage_text = p["text"]
    span = locate_quote(quote, passage_text) if quote else None
    joined_with = None
    if quote and span is None:
        # A quote that runs across a chunk boundary: show the two passages joined.
        for n in nbs:
            if abs(n["position"] - p["position"]) == 1 and same_turn(n, p):
                text = f"{n['text']} {p['text']}" if n["position"] < p["position"] else f"{p['text']} {n['text']}"
                span = locate_quote(quote, text)
                if span:
                    passage_text, joined_with = text, n["id"]
                    break
    context = [
        {"id": n["id"], "position": n["position"], "text": n["text"], "is_target": n["id"] == passage_id}
        for n in nbs if n["id"] != joined_with
    ]
    stored = f"/document/{doc['id']}?passage={passage_id}"
    if doc["source"] == "sec_edgar":
        link, label = text_fragment_link(doc["source_url"], quote), "Open on sec.gov"
    elif doc["source"] == "alpha_vantage":
        link, label = stored, "Open stored copy"
    else:
        link = doc["source_url"] or stored
        label = "Open source page" if doc["source_url"] else "Open stored copy"
    tier = tiers.get(doc["source"], "unknown")
    if doc["source"] == "alpha_vantage":
        tier = "secondary, via Alpha Vantage"
    elif doc["source"] == "company":
        tier = "primary, published by the company"
    also_in = []
    if quote:
        rows = conn.execute(
            "SELECT DISTINCT d.ticker, d.fiscal_period, doc.doc_type FROM visible_disclosures d "
            "JOIN documents doc ON doc.id = d.document_id WHERE d.ticker = %s AND d.document_id <> %s "
            "AND lower(d.exact_quote) = lower(%s) LIMIT 10",
            (p["ticker"], p["document_id"], quote),
        ).fetchall()
        also_in = [dict(r) for r in rows]
    return {
        "passage_id": passage_id, "quote": quote, "quote_found": span is not None,
        "quote_start": span[0] if span else None, "quote_end": span[1] if span else None,
        "passage_text": passage_text, "context": context, "ticker": p["ticker"], "company": company,
        "doc_type": doc["doc_type"], "fiscal_period": doc["fiscal_period"],
        "published_on": doc["published_on"], "section": p["section"],
        "section_title": section_title(p["section"], doc["doc_type"]), "speaker": p["speaker"],
        "speaker_role": p["speaker_role"], "call_part": p["call_part"], "page": p["page"],
        "source": doc["source"], "tier": tier, "link": link, "link_label": label,
        "stored_copy": stored, "document_id": doc["id"], "also_in": also_in,
    }


# --- Overview ------------------------------------------------------------------------------


def companies(conn: psycopg.Connection) -> list[dict]:
    details = company_details()
    out = []
    for c in documents.list_companies(conn):
        d = details.get(c["ticker"], {})
        out.append({"ticker": c["ticker"], "name": c["name"], "cik": c["cik"], "segment": d.get("segment")})
    return out


def overview(conn: psycopg.Connection, segment: str | None = None) -> dict:
    comps = [c for c in companies(conn) if not segment or c["segment"] == segment]
    tickers = [c["ticker"] for c in comps]
    cells = ddb.counts_by_company_period(conn, tickers or None)
    coverage = documents.coverage(conn, tickers or None)
    periods = sorted({r["fiscal_period"] for r in coverage} | {r["fiscal_period"] for r in cells})
    totals = conn.execute(
        "SELECT (SELECT count(*) FROM visible_disclosures WHERE disclosure_type <> 'risk_boilerplate' "
        "AND ticker = ANY(%(t)s)) AS disclosures, "
        "(SELECT count(*) FROM visible_disclosures WHERE disclosure_type <> 'risk_boilerplate' "
        "AND ticker = ANY(%(t)s) AND (amount_value IS NOT NULL OR metric_value IS NOT NULL)) AS quantified, "
        "(SELECT count(*) FROM initiatives WHERE merged_into_id IS NULL AND review_status <> 'rejected' "
        "AND ticker = ANY(%(t)s)) AS initiatives, "
        "(SELECT count(*) FROM documents WHERE is_current AND status IN ('ready', 'chunked') "
        "AND ticker = ANY(%(t)s)) AS documents",
        {"t": tickers},
    ).fetchone()
    return {"companies": comps, "periods": periods, "cells": cells, "coverage": coverage,
            "totals": dict(totals), "segments": sorted({c["segment"] for c in companies(conn) if c["segment"]})}


# --- Company and initiative ----------------------------------------------------------------


def company(conn: psycopg.Connection, ticker: str) -> dict | None:
    match = [c for c in companies(conn) if c["ticker"] == ticker]
    if not match:
        return None
    timeline_cfg = cached_config("extraction").get("timeline", {})
    coverage = documents.coverage(conn, [ticker])
    names = {k: d["name"] for k, d in definitions.load_all().items()}
    return {
        **match[0],
        "initiatives": timeline.company_timeline(conn, ticker, timeline_cfg),
        "coverage": coverage,
        "periods": [r["fiscal_period"] for r in coverage],
        "document_kinds": documents.kinds_for_company(conn, ticker),
        "kpi_values": [{**v, "kpi_name": names.get(v["kpi_id"], v["kpi_id"])}
                       for v in kpis.list_values(conn, ticker=ticker)],
        "coverage_rule": timeline_cfg.get("coverage_rule", "filing_and_call"),
    }


def initiative(conn: psycopg.Connection, initiative_id: int) -> dict | None:
    ini = initiatives.get(conn, initiative_id)
    if ini is None:
        return None
    ini = {k: v for k, v in ini.items() if k != "embedding"}
    ids = initiatives.merged_ids(conn, initiative_id)
    items = [dict(d) for i in ids for d in ddb.for_initiative(conn, i)]
    items.sort(key=lambda d: (d.get("fiscal_period") or "", d["id"]))
    merged = [{"id": i, "name": initiatives.get(conn, i)["name"]} for i in ids if i != initiative_id]
    timeline_cfg = cached_config("extraction").get("timeline", {})
    status = next((t for t in timeline.company_timeline(conn, ini["ticker"], timeline_cfg)
                   if t["id"] == initiative_id), None)
    return {
        **ini, "disclosures": items, "events": [dict(e) for e in initiatives.events_for(conn, [initiative_id])],
        "target_outcomes": [dict(t) for t in initiatives.target_outcomes_for(conn, [d["id"] for d in items])],
        "merged": merged, "status": status["status"] if status else None,
        "quiet_since": status["quiet_since"] if status else None,
    }


# --- KPIs ----------------------------------------------------------------------------------


def kpi_list(conn: psycopg.Connection) -> dict:
    defs = definitions.load_all()
    values = [dict(v) for v in kpis.list_values(conn)]
    comps = companies(conn)
    grid = []
    for c in comps:
        row = {"ticker": c["ticker"], "name": c["name"], "segment": c["segment"], "kpis": {}}
        for kpi_id in defs:
            vs = [v for v in values if v["kpi_id"] == kpi_id and v["ticker"] == c["ticker"]]
            computed = [v for v in vs if v["status"] == "computed"]
            if computed:
                row["kpis"][kpi_id] = {"status": "computed", "count": len(computed)}
            elif vs:
                row["kpis"][kpi_id] = {"status": "not_computable", "reason": vs[0]["reason"]}
            else:
                row["kpis"][kpi_id] = {"status": "not_run"}
        grid.append(row)
    return {"definitions": [definitions.public_view(d) for d in defs.values()], "coverage": grid}


def kpi_detail(conn: psycopg.Connection, kpi_id: str) -> dict:
    kpi = definitions.load(kpi_id)
    return {"definition": definitions.public_view(kpi),
            "values": [dict(v) for v in kpis.list_values(conn, kpi_id=kpi_id)]}


def lineage(conn: psycopg.Connection, value_id: int) -> dict | None:
    value = kpis.get_value(conn, value_id)
    if value is None:
        return None
    inputs = [dict(i) for i in kpis.inputs_for(conn, value_id)]
    score_ids = [i["criterion_score_id"] for i in inputs if i["criterion_score_id"]]
    scores = {s["id"]: dict(s) for s in (assessments.get(conn, sid) for sid in score_ids) if s}
    evidence = assessments.evidence_for(conn, score_ids) if score_ids else []
    for e in evidence:
        scores[e["criterion_score_id"]].setdefault("evidence", []).append(dict(e))
    meas = []
    for i in inputs:
        if i["time_measurement_id"]:
            m = measurements.get(conn, i["time_measurement_id"])
            if m:
                meas.append(dict(m))
    discl = [dict(ddb.get(conn, i["disclosure_id"])) for i in inputs if i["disclosure_id"]]
    kpi = definitions.load(value["kpi_id"])
    criteria_meta = {}
    if kpi["method"] == "rubric":
        for d, c, spec in definitions.criteria(kpi):
            criteria_meta[c] = {"dimension": d, "dimension_name": kpi["dimensions"][d].get("name", d),
                                "question": spec["question"]}
    return {"value": dict(value), "inputs": inputs, "criterion_scores": list(scores.values()),
            "criteria": criteria_meta, "time_measurements": meas, "disclosures": discl,
            "definition": definitions.public_view(kpi)}


def ingestion_status(conn: psycopg.Connection) -> dict:
    totals = conn.execute(
        "SELECT count(*) AS passages, count(embedding) AS embedded FROM passages").fetchone()
    return {
        "counts": documents.status_counts(conn), "flagged": [dict(r) for r in documents.flagged(conn)],
        "passages": totals["passages"], "embedded": totals["embedded"],
        "embed_today": runs.usage_today(conn, "embed"),
        "recent_runs": [dict(r) for r in runs.recent_runs(conn, 10)],
    }
