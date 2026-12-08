"""Run the evals and write a scorecard.

    python -m agentic_ai.evals.run                      # everything
    python -m agentic_ai.evals.run --only retrieval     # groups: retrieval, generation,
                                                        # hard_cases, consistency, grader, monitoring
    python -m agentic_ai.evals.run --no-llm             # only what needs no LLM calls
    python -m agentic_ai.evals.run --refresh-db         # rebuild the eval database copy

The pipeline runs in a separate eval database (<your database>_eval), never in the real one.
Each run writes evals/results/<date>_<time>.json and .md, and compares itself with the
previous run, so a prompt or model change shows what got better or worse.
"""

import argparse
import json
import logging
import sys
from datetime import datetime
from pathlib import Path

from agentic_ai.analysis.disclosures.judge import decided_precedents
from agentic_ai.analysis.search import QueryEmbedder
from agentic_ai.config import ROOT, load_config
from agentic_ai.database import connection, monitoring
from agentic_ai.evals import answers as answer_set
from agentic_ai.evals import consistency, evaldb, generation, grader, hard_cases, retrieval
from agentic_ai.evals.metrics import show
from agentic_ai.fileio import atomic_write_text
from agentic_ai.ingestion.embed import get_embedder
from agentic_ai.ingestion.watch import setup_logging

log = logging.getLogger("agentic_ai.evals")
RESULTS = ROOT / "evals" / "results"
GROUPS = ["retrieval", "generation", "hard_cases", "consistency", "grader", "monitoring"]
LLM_GROUPS = {"generation", "hard_cases", "consistency", "grader"}


def _versions() -> dict:
    stages = load_config("extraction")["stages"]
    return {name: f"{s['model'].split(':', 1)[-1]} / {s['prompt_version']}" for name, s in stages.items()}


def run(groups: list[str], refresh: bool = False, answers_path: Path | None = None) -> dict:
    answers = answer_set.load(answers_path or answer_set.ANSWER_SET)
    cases = answer_set.load_hard_cases()
    case_tickers = set()
    with connection.connect() as main:
        for c in cases:
            row = main.execute("SELECT ticker FROM passages WHERE id = %s", (c["passage_id"],)).fetchone()
            if row:
                case_tickers.add(row["ticker"])
    tickers = sorted(set(answers.tickers) | (case_tickers if "hard_cases" in groups else set()))
    url = evaldb.ensure(tickers, refresh)
    embedder = get_embedder()
    qe = QueryEmbedder(embedder)
    result = {"date": datetime.now().isoformat(timespec="seconds"), "versions": _versions(),
              "answer_set": {"documents": len(answers.documents), "status": answers.status_counts(),
                             "required_disclosures": sum(len(d.required()) for d in answers.documents if d.label_disclosures),
                             "time_measurements": sum(len(d.time_measurements) for d in answers.documents),
                             "queries": len(answers.queries), "criteria": len(answers.criteria)},
              "groups": groups}
    with connection.connect(url) as conn, connection.connect() as main:
        if "retrieval" in groups:
            log.info("retrieval evals")
            result["R1_extraction_search"] = retrieval.extraction_search(conn, answers, qe)
            result["R2_criterion_search"] = retrieval.criterion_search(answers)
            result["R3_teg_search"] = retrieval.teg_search(conn, answers, qe)
            result["R4_evidence_search"] = retrieval.evidence_search(conn, answers, qe)
        if "generation" in groups:
            log.info("running the pipeline on the answer-set documents (eval database)")
            result["pipeline"] = generation.run_pipeline(conn, answers, qe, embedder)
            result["G1_extraction"] = generation.extraction(conn, answers)
            result["G2_judge"] = generation.judge_eval(conn, answers)
            result["G3_linking"] = generation.linking(conn, answers)
            result["G4_G5_criteria"] = generation.criteria(answers)
            result["G6_teg"] = generation.teg(conn, answers)
        if "hard_cases" in groups:
            log.info("hard cases")
            result["hard_cases"] = hard_cases.run(conn, cases, decided_precedents(main), embedder)
        if "consistency" in groups:
            log.info("consistency")
            result["G7_consistency"] = {"rerun": consistency.rerun(conn, answers),
                                        "across_filings": consistency.across_filings(main)}
        if "grader" in groups:
            log.info("grading free text")
            result["free_text"] = {"summaries": grader.summaries(conn), "rationales": grader.rationales(main, conn, qe)}
        if "monitoring" in groups:
            rows = [dict(r) for r in monitoring.agreement(main)]
            result["monitoring"] = {"totals": monitoring.totals(rows), "weeks": len(rows)}
    return result


# --- scorecard ----------------------------------------------------------------------------------


def _flat(result: dict, prefix: str = "") -> dict:
    """Every metric with a numeric value, by dotted path, for comparing runs."""
    out = {}
    for k, v in result.items():
        path = f"{prefix}{k}"
        if isinstance(v, dict):
            if "value" in v and "den" in v:
                if v["value"] is not None:
                    out[path] = v["value"]
            else:
                out.update(_flat(v, path + "."))
        elif isinstance(v, (int, float)) and not isinstance(v, bool) and k in ("f1", "mrr"):
            out[path] = v
    return out


def _previous() -> dict | None:
    files = sorted(RESULTS.glob("*.json"))
    return json.loads(files[-1].read_text(encoding="utf-8")) if files else None


def scorecard(r: dict, previous: dict | None) -> str:
    L = [f"# Eval scorecard, {r['date']}", ""]
    a = r["answer_set"]
    L += [f"Answer set: {a['documents']} documents ({', '.join(f'{v} {k}' for k, v in a['status'].items())}), "
          f"{a['required_disclosures']} required disclosures, {a['time_measurements']} time measurements, "
          f"{a['queries']} search questions, {a['criteria']} labeled company-years of criteria.", ""]
    if "draft" in a["status"]:
        L += ["> The answer set is a draft labeled by an AI assistant and not yet checked by a person. "
              "Treat these numbers as provisional.", ""]
    L += ["Versions: " + "; ".join(f"{k} = {v}" for k, v in r["versions"].items()), ""]

    def prf(p):
        return f"precision {show(p['precision'])}, recall {show(p['recall'])}, F1 {p['f1'] if p['f1'] is not None else 'n/a'}"

    if "R1_extraction_search" in r:
        L += ["## Retrieval", "", "| Eval | Result |", "|---|---|"]
        for mode, m in r["R1_extraction_search"]["modes"].items():
            L.append(f"| R1 extraction search, {mode} | recall {show(m['recall'])}, {m['passages_per_document']} passages per document |")
        L.append(f"| R2 criterion evidence search | {r['R2_criterion_search']['note']} |")
        t = r["R3_teg_search"]
        L.append(f"| R3 TEG search | recall@30 {show(t.get('recall_at_30'))} |")
        e = r["R4_evidence_search"]
        L.append(f"| R4 Evidence Search | recall@10 {show(e['recall_at_10'])}, MRR {e['mrr']} over {e['queries']} questions |")
        L += _list("Labeled disclosures hybrid search didn't send to the LLM", r["R1_extraction_search"]["missed_by_hybrid"])
        L += _list("TEG labels the TEG search missed", t.get("missed", []))
        L += _list("Evidence Search questions without a hit in the top 10", e["misses"])
    if "G1_extraction" in r:
        g = r["G1_extraction"]
        L += ["## LLM answers", "", "| Eval | Result |", "|---|---|",
              f"| G1 extraction (extractor alone) | {prf(g['extractor'])} |",
              f"| G1 what reaches pages and KPIs (after rules and judge) | {prf(g['after_rules_and_judge'])} |",
              f"| G1 field accuracy on matched pairs | type {show(g['type_accuracy'])}, scope {show(g['scope_accuracy'])}, amount {show(g['amount_accuracy'])} |",
              f"| G1 quote-check failures | {show(g['quote_check_failures'])} |"]
        j = r["G2_judge"]
        c = j["confusion"]
        L.append(f"| G2 judge | catch rate {show(j['catch_rate'])}, false-drop rate {show(j['false_drop_rate'])}, "
                 f"leaks {c['bad_kept']} (real kept {c['real_kept']}, real dropped {c['real_dropped']}, bad dropped {c['bad_dropped']}) |")
        lk = r["G3_linking"]
        L.append(f"| G3 linking (pairwise, {lk['items']} disclosures) | {prf(lk)} |")
        L.append(f"| G4/G5 criterion scores and check | {r['G4_G5_criteria']['note']} |")
        tg = r["G6_teg"]
        L.append(f"| G6 TEG | {prf(tg['measurements'])}; before {show(tg['before_accuracy'])}, after {show(tg['after_accuracy'])}, "
                 f"reduction {show(tg['reduction_accuracy'])}, time type {show(tg['time_type_accuracy'])} |")
        L += _list("Missed by extraction", g["missed"])
        L += _list("Extracted but not in the labels (precision errors, before rules and judge)", g["not_in_labels"])
        L += _list("Reached pages without a label (leaked past rules and judge)", g["reached_pages_unlabeled"])
        L += _list("Type differs from the label", g.get("type_wrong", []))
        L += _list("Scope differs from the label", g.get("scope_wrong", []))
        L += _list("Judge dropped a real disclosure", j["false_drops"])
        L += _list("TEG missed", tg["missed"])
        L += _list("TEG not in labels", tg["not_in_labels"])
        L += [f"Pipeline calls: {json.dumps(r['pipeline'])}", ""]
    if "hard_cases" in r:
        h = r["hard_cases"]
        L += ["## Hard cases", "", f"Passed {show(h['passed'])}.", "", "| Case | Expected | Got | Pass | Detail |", "|---|---|---|---|---|"]
        for c in h["cases"]:
            L.append(f"| {c['id']} | {c['expect']} | {c['outcome']} | {'yes' if c['passed'] else '**no**'} | {c['detail'][:160]} |")
        L.append("")
    if "G7_consistency" in r:
        rr, af = r["G7_consistency"]["rerun"], r["G7_consistency"]["across_filings"]
        L += ["## Consistency", "", f"- Judge gives the same verdict when asked twice: {show(rr['judge_same_verdict'])}",
              f"- Extraction gives the same result for a labeled sentence when asked twice: {show(rr['extraction_same_result'])}",
              f"- Identical quotes across filings (real database, {af['groups']} groups): same type {show(af['same_type'])}, "
              f"same judge verdict {show(af['same_judge_verdict'])}", ""]
        L += _list("Extraction changed between two identical calls", rr["extraction_changed"])
        L += _list("Identical quotes labeled differently across filings", af["mixed"])
    if "free_text" in r:
        L += ["## Free text (grader: different model family)", ""]
        for name, g in r["free_text"].items():
            L.append(f"- {name}: supported {show(g['supported'])}, unsupported {show(g['unsupported'])} of {g['items']}")
        L.append("")
        for name, g in r["free_text"].items():
            L += _list(f"Flagged {name}, for a person to spot-check", g["flagged_for_spot_check"])
    if "monitoring" in r:
        t = r["monitoring"]["totals"]
        L += ["## Production: reviewers vs. the automatic checks", ""]
        if not t:
            L += ["No reviewer decisions on checked items yet.", ""]
        else:
            L += [f"- Judge drops overturned: {t['judge_drops_overturned']} of {t['judge_drops_reviewed']}",
                  f"- Judge keeps overturned: {t['judge_keeps_overturned']} of {t['judge_keeps_reviewed']}",
                  f"- Check disagreements the reviewer took: {t['check_disagreements_right']} of {t['check_disagreements_reviewed']}",
                  f"- Check agreements overturned: {t['check_agreements_overturned']} of {t['check_agreements_reviewed']}",
                  f"- Links rejected: {t['links_rejected']} of {t['links_confirmed'] + t['links_rejected']}", ""]
    if previous:
        now, before = _flat(r), _flat(previous)
        changes = [(k, before[k], now[k]) for k in sorted(now) if k in before and abs(now[k] - before[k]) > 1e-9]
        L += [f"## Compared with the previous run ({previous['date']})", ""]
        L += [f"- {k}: {b:.2f} → {n:.2f} ({'+' if n > b else ''}{(n - b) * 100:.0f} points)" for k, b, n in changes] or ["No metric changed."]
        L.append("")
    return "\n".join(L)


def _list(title: str, items: list[str], limit: int = 25) -> list[str]:
    if not items:
        return []
    out = [f"**{title}** ({len(items)}):", ""] + [f"- {x}" for x in items[:limit]]
    if len(items) > limit:
        out.append(f"- … and {len(items) - limit} more")
    return out + [""]


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Run the evals and write a scorecard.")
    parser.add_argument("--only", help=f"Comma-separated groups: {', '.join(GROUPS)}")
    parser.add_argument("--no-llm", action="store_true", help="Skip the groups that make LLM calls")
    parser.add_argument("--refresh-db", action="store_true", help="Rebuild the eval database copy")
    parser.add_argument("--answers", type=Path, help="Another answer-set file")
    args = parser.parse_args(argv)
    setup_logging("evals.log")
    groups = args.only.split(",") if args.only else list(GROUPS)
    unknown = set(groups) - set(GROUPS)
    if unknown:
        raise SystemExit(f"Unknown group(s): {', '.join(sorted(unknown))}")
    if args.no_llm:
        groups = [g for g in groups if g not in LLM_GROUPS]
    previous = _previous()
    result = run(groups, args.refresh_db, args.answers)
    stamp = datetime.now().strftime("%Y-%m-%d_%H%M%S")
    text = scorecard(result, previous)
    atomic_write_text(RESULTS / f"{stamp}.json", json.dumps(result, indent=1, default=str))
    atomic_write_text(RESULTS / f"{stamp}.md", text)
    # A redirected Windows console uses cp1252, which can't print the arrows in the scorecard.
    sys.stdout.reconfigure(errors="replace")
    print(text)
    print(f"\nScorecard written to evals/results/{stamp}.md")


if __name__ == "__main__":
    main()
