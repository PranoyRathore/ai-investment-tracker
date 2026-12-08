"""Retrieval evals: did the right passages reach the LLM?

R1  extraction search: the share of labeled disclosures whose passage is among the passages
    sent to the extraction LLM, for keyword, vector and hybrid search, with passages per
    document (which drives cost).
R2  criterion evidence search: needs labeled criterion scores (reported as "no labels").
R3  TEG search: the share of labeled time measurements among the passages the TEG stage reads.
R4  Evidence Search: Recall@10 and MRR for questions a user would ask.

A labeled quote counts as retrieved when it is in a retrieved passage, in a neighbour shown
with it as context, or across the boundary with a neighbour (the same rule as the quote check).
"""

import psycopg

from agentic_ai.analysis.disclosures import extract
from agentic_ai.analysis.search import QueryEmbedder, locate, multi_search, search
from agentic_ai.database import passages
from agentic_ai.database.passages import RRF_K, Filters
from agentic_ai.evals import metrics
from agentic_ai.evals.answers import AnswerSet
from agentic_ai.evals.matching import contains
from agentic_ai.kpis import definitions


def _document(conn: psycopg.Connection, raw_path: str) -> dict | None:
    return conn.execute("SELECT * FROM documents WHERE raw_path = %s AND is_current", (raw_path,)).fetchone()


def _vector_candidates(conn, document_id: int, lexicon: dict, qe: QueryEmbedder) -> list[dict]:
    """The extraction search with only the vector half: concept queries merged by RRF."""
    s = lexicon.get("search", {})
    limit = s.get("passages_per_document", 12)
    filters = Filters(document_ids=[document_id], company_speakers_only=True, include_tables=False)
    scores, rows = {}, {}
    for q in lexicon["concept_queries"]:
        for rank, row in enumerate(passages.vector_search(conn, qe(conn, q), filters, limit), 1):
            scores[row["id"]] = scores.get(row["id"], 0) + 1 / (RRF_K + rank)
            rows.setdefault(row["id"], row)
    return [rows[i] for i in sorted(scores, key=lambda i: -scores[i])[:limit]]


def _found(conn, quote: str, rows: list[dict]) -> bool:
    return any(locate(conn, quote, r, 1) for r in rows)


def extraction_search(conn: psycopg.Connection, answers: AnswerSet, qe: QueryEmbedder) -> dict:
    lexicon = extract.load_lexicon()
    modes = {
        "keyword": lambda doc_id: extract.candidates(conn, doc_id, lexicon, None),
        "vector": lambda doc_id: _vector_candidates(conn, doc_id, lexicon, qe),
        "hybrid (production)": lambda doc_id: extract.candidates(conn, doc_id, lexicon, qe),
    }
    out, missed = {}, []
    for name, fn in modes.items():
        found = total = sent = docs = 0
        for d in answers.documents:
            if not d.label_disclosures:
                continue
            doc = _document(conn, d.raw_path)
            if doc is None:
                continue
            rows = fn(doc["id"])
            docs += 1
            sent += len(rows)
            for lab in d.required():
                total += 1
                if _found(conn, lab["quote"], rows):
                    found += 1
                elif name.startswith("hybrid"):
                    missed.append(f"{d.raw_path}: {lab['quote'][:120]}")
        out[name] = {"recall": metrics.rate(found, total), "passages_per_document": round(sent / docs, 1) if docs else None}
    conn.commit()
    return {"modes": out, "missed_by_hybrid": missed}


def teg_search(conn: psycopg.Connection, answers: AnswerSet, qe: QueryEmbedder) -> dict:
    kpi = next((k for k in definitions.load_all().values() if k["method"] == "measurement"), None)
    if kpi is None:
        return {"note": "no measurement KPI defined"}
    s = kpi["search"]
    found = total = 0
    missed = []
    by_ticker: dict[str, list[dict]] = {}
    for d in answers.documents:
        for m in d.time_measurements:
            if not m.get("optional"):
                by_ticker.setdefault(d.ticker, []).append(m)
    for ticker, labels in by_ticker.items():
        filters = Filters(tickers=[ticker], company_speakers_only=True, include_tables=False)
        rows = multi_search(conn, s["concept_queries"], filters, qe, per_query=30, limit=30,
                            terms=s.get("terms"), term_limit=0).rows
        for m in labels:
            total += 1
            if _found(conn, m["quote"], rows):
                found += 1
            else:
                missed.append(f"{ticker}: {m['quote'][:120]}")
    conn.commit()
    return {"recall_at_30": metrics.rate(found, total), "missed": missed}


def evidence_search(conn: psycopg.Connection, answers: AnswerSet, qe: QueryEmbedder, k: int = 10) -> dict:
    """The same search call as the Evidence Search page."""
    ranks, misses = [], []
    for q in answers.queries:
        filters = Filters(tickers=[q["ticker"]] if q.get("ticker") else [], include_tables=False)
        rows = search(conn, q["query"], filters, qe, limit=25, match_any=len(q["query"].split()) > 3).rows
        rank = next((i for i, r in enumerate(rows, 1) if any(contains(r["text"], rel) for rel in q["relevant"])), None)
        ranks.append(rank)
        if rank is None or rank > k:
            misses.append(f"{q['query']} (rank {rank or 'not in top 25'})")
    conn.commit()
    return {**metrics.ranking(ranks, k), "misses": misses}


def criterion_search(answers: AnswerSet) -> dict:
    if not answers.criteria:
        return {"note": "no labeled criterion scores yet (criteria: [] in the answer set)"}
    return {"note": "criterion search eval not run: labeled criteria found, but evidence quotes are needed"}
