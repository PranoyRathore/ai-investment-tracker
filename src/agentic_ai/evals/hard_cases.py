"""Hard cases: known traps run through the same steps as production, one passage at a time.

For each case: the code boilerplate rules, then extraction, then the judge (with the
reviewer's past decisions as examples, minus any decision on the case's own sentence, so the
answer isn't handed to it). The outcome is keep (a non-boilerplate disclosure for the
sentence survives the judge) or drop.
"""

import psycopg

from agentic_ai.analysis.disclosures import boilerplate, extract, judge
from agentic_ai.analysis.llm import StructuredLLM
from agentic_ai.config import company_details, load_config, load_prompt
from agentic_ai.database import documents, passages, runs
from agentic_ai.evals import metrics
from agentic_ai.evals.matching import contains, overlap, quotes_match


def run(conn: psycopg.Connection, cases: list[dict], precedents: list, embedder) -> dict:
    stages = load_config("extraction")["stages"]
    names = {t: d["name"] for t, d in company_details().items()}
    run_id = runs.start_run(conn, "eval-hard-cases", stages["extract"]["model"], stages["extract"]["prompt_version"])
    ext = StructuredLLM(conn, "extract", stages["extract"], extract.ExtractionAnswer, run_id)
    system = load_prompt("extract.md")
    results = []
    for case in cases:
        p = passages.get(conn, case["passage_id"])
        if p is None:
            results.append({**case, "outcome": "missing passage", "passed": False, "detail": "passage not in the eval database"})
            continue
        doc = documents.get(conn, p["document_id"])
        rule = boilerplate.classify(conn, p)
        outcome, detail, quote = "drop", "", None
        if rule:
            detail = f"code rule: {rule}"
        else:
            answer, _, _ = ext(system, extract._batch_prompt(conn, doc, names.get(doc["ticker"], doc["ticker"]), [p], 1))
            hits = sorted((d for d in answer.disclosures if quotes_match(case["quote"], d.exact_quote)),
                          key=lambda d: -overlap(case["quote"], d.exact_quote))
            if not hits:
                detail = "not extracted"
            elif hits[0].disclosure_type == "risk_boilerplate":
                detail = "extracted as boilerplate"
            else:
                quote = hits[0].exact_quote
                own = [x for x in precedents if not quotes_match(case["quote"], x.quote)]
                j = judge.Judge(conn, stages["judge"], run_id, embedder, precedents=own)
                verdict = j({"id": -1, "ticker": doc["ticker"], "document_id": doc["id"], "passage_id": p["id"],
                             "exact_quote": quote}, names.get(doc["ticker"], doc["ticker"]))
                outcome = verdict.verdict
                detail = f"judge {verdict.verdict} ({verdict.problem}): {verdict.reason}"
        passed = outcome == case["expect"]
        if passed and outcome == "keep" and case.get("quote_must_contain") and not contains(quote or "", case["quote_must_contain"]):
            passed = False
            detail += f" | quote lacks “{case['quote_must_contain']}”: {quote}"
        results.append({"id": case["id"], "expect": case["expect"], "outcome": outcome, "passed": passed, "detail": detail})
    runs.finish_run(conn, run_id)
    conn.commit()
    return {"passed": metrics.rate(sum(r["passed"] for r in results), len(results)), "cases": results}
