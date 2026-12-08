"""Consistency (G7). No labels needed.

- Rerun: the same inputs sent twice, with the cache bypassed, to see how often the answer
  changes. Done for the judge (keep or drop) and for extraction (is the labeled sentence
  extracted, and with which type).
- Across filings: text that appears word for word in several filings of one company should
  get the same label every time. Read from the real database, without changing it.
"""

import psycopg

from agentic_ai.analysis.disclosures import extract, judge
from agentic_ai.analysis.llm import StructuredLLM
from agentic_ai.config import company_details, load_config, load_prompt
from agentic_ai.database import documents, passages, runs
from agentic_ai.evals import metrics
from agentic_ai.evals.answers import AnswerSet
from agentic_ai.evals.matching import contains, quotes_match


def _bypass(stage_cfg: dict, tag: str) -> dict:
    # A different prompt version gives a different cache key, so the call is really made again.
    return {**stage_cfg, "prompt_version": f"{stage_cfg['prompt_version']}#rerun-{tag}"}


def rerun(conn: psycopg.Connection, answers: AnswerSet, sample: int = 30) -> dict:
    stages = load_config("extraction")["stages"]
    names = {t: d["name"] for t, d in company_details().items()}
    run_id = runs.start_run(conn, "eval-consistency")
    # Judge: the same items, twice.
    items = conn.execute(
        "SELECT * FROM disclosures WHERE superseded_by_run_id IS NULL AND judge_verdict IS NOT NULL "
        "AND decision_copied_from IS NULL ORDER BY id LIMIT %s", (sample,)).fetchall()
    verdicts = []
    for tag in ("a", "b"):
        j = judge.Judge(conn, _bypass(stages["judge"], tag), run_id, None, precedents=[])
        verdicts.append([j(d, names.get(d["ticker"], d["ticker"])).verdict for d in items])
    judge_same = sum(a == b for a, b in zip(*verdicts))
    # Extraction: each labeled sentence's passage, twice.
    system = load_prompt("extract.md")
    ext_same = ext_n = 0
    changed = []
    for d in answers.documents:
        doc = conn.execute("SELECT * FROM documents WHERE raw_path = %s AND is_current", (d.raw_path,)).fetchone()
        doc_passages = conn.execute("SELECT id, text FROM passages WHERE document_id = %s ORDER BY position",
                                    (doc["id"],)).fetchall()
        for lab in d.required():
            start = " ".join(lab["quote"].split()[:8])
            row = next((r for r in doc_passages if contains(r["text"], start)), None)
            if row is None:
                continue
            seen = []
            for tag in ("a", "b"):
                llm = StructuredLLM(conn, "extract", _bypass(stages["extract"], tag), extract.ExtractionAnswer, run_id)
                answer, _, _ = llm(system, extract._batch_prompt(conn, documents.get(conn, doc["id"]),
                                                                 names.get(doc["ticker"], doc["ticker"]),
                                                                 [passages.get(conn, row["id"])], 1))
                hit = next((x for x in answer.disclosures if quotes_match(lab["quote"], x.exact_quote)), None)
                seen.append(hit.disclosure_type if hit else None)
            ext_n += 1
            ext_same += seen[0] == seen[1]
            if seen[0] != seen[1]:
                changed.append(f"{lab['quote'][:100]}: {seen[0]} vs {seen[1]}")
    runs.finish_run(conn, run_id)
    conn.commit()
    return {"judge_same_verdict": metrics.rate(judge_same, len(items)),
            "extraction_same_result": metrics.rate(ext_same, ext_n), "extraction_changed": changed}


def across_filings(conn: psycopg.Connection) -> dict:
    """In the real database: groups of identical quotes (same company, two or more current
    copies) and the share that got one label for every copy."""
    rows = conn.execute(
        """
        SELECT ticker, quote_key, count(*) AS copies,
               count(DISTINCT disclosure_type) AS types,
               count(DISTINCT coalesce(judge_verdict, 'none')) AS verdicts,
               min(left(exact_quote, 100)) AS sample
        FROM disclosures WHERE superseded_by_run_id IS NULL AND quote_verified
        GROUP BY ticker, quote_key HAVING count(*) > 1
        """
    ).fetchall()
    same_type = sum(r["types"] == 1 for r in rows)
    same_verdict = sum(r["verdicts"] == 1 for r in rows)
    mixed = [f"{r['ticker']} x{r['copies']}: {r['sample']}" for r in rows if r["types"] > 1 or r["verdicts"] > 1]
    return {"groups": len(rows), "same_type": metrics.rate(same_type, len(rows)),
            "same_judge_verdict": metrics.rate(same_verdict, len(rows)), "mixed": mixed[:15]}
