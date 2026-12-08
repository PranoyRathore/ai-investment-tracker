"""LLM answer evals. The production pipeline runs on the answer-set documents inside the eval
database (extraction, boilerplate rules, judge, linking, TEG measurement); its stored output
is then compared with the labels.

G1  extraction: precision, recall and F1 of disclosures; type, scope and amount accuracy on
    matched pairs; quote-check failure rate. Reported for the extractor alone and for what
    finally reaches pages and KPIs (after the code rules and the judge).
G2  judge: catch rate (bad items dropped), false-drop rate (good items sent to review) and
    leaks (bad items kept with no human check).
G3  linking: pairwise precision and recall of the initiative grouping.
G6  TEG: precision and recall of time measurements and accuracy of their numbers.

Labels marked optional are neither rewarded nor penalised: an output matching one isn't a
true or false positive, and an unmatched one isn't a miss.
"""

import logging

import psycopg

from agentic_ai.analysis.disclosures import boilerplate, extract, judge, link, scope
from agentic_ai.analysis.kpi_evidence import measure
from agentic_ai.analysis.llm import StructuredLLM
from agentic_ai.analysis.search import QueryEmbedder
from agentic_ai.config import company_details, load_config
from agentic_ai.database import disclosures as ddb
from agentic_ai.database import initiatives as idb
from agentic_ai.database import runs
from agentic_ai.evals import metrics
from agentic_ai.evals.answers import AnswerSet, LabeledDocument
from agentic_ai.evals.matching import match, quotes_match
from agentic_ai.kpis import definitions

log = logging.getLogger("agentic_ai.evals")


def _document(conn, raw_path: str) -> dict | None:
    return conn.execute("SELECT * FROM documents WHERE raw_path = %s AND is_current", (raw_path,)).fetchone()


# --- running the pipeline -------------------------------------------------------------------


def _drop_older_versions(conn, document_id: int, model: str, prompt_version: str, run_id: int) -> None:
    """Supersede rows written by another extraction model or prompt version. Production keeps a
    row whose quote is produced again, so its review and links survive, but the row keeps the
    old version's summary and labels. The eval database has no reviews to keep, and the scores
    must describe the version being tested, so every row is written fresh."""
    old = [r["id"] for r in ddb.active_for_document(conn, document_id)
           if (r["model"], r["prompt_version"]) != (model, prompt_version)]
    if old:
        ddb.supersede(conn, old, run_id)
        log.info("superseded %d rows from older extraction versions in document %s", len(old), document_id)


def run_pipeline(conn: psycopg.Connection, answers: AnswerSet, qe: QueryEmbedder, embedder) -> dict:
    """Run every LLM stage the evals score, with the production settings. Answers are cached
    in the eval database, so an unchanged rerun makes no new LLM calls."""
    cfg = load_config("extraction")
    stages = cfg["stages"]
    names = {t: d["name"] for t, d in company_details().items()}
    lexicon = extract.load_lexicon()
    stats = {}
    run_id = runs.start_run(conn, "eval", stages["extract"]["model"], stages["extract"]["prompt_version"], answers.tickers)
    llm = StructuredLLM(conn, "extract", stages["extract"], extract.ExtractionAnswer, run_id)
    vkey = extract.version_key(stages["extract"], lexicon)
    extracted_tickers = set()
    for d in answers.documents:
        doc = _document(conn, d.raw_path)
        if doc is None:
            raise RuntimeError(f"{d.raw_path} isn't in the eval database")
        if d.label_disclosures:
            _drop_older_versions(conn, doc["id"], llm.model, llm.prompt_version, run_id)
            extract.extract_document(conn, doc, names.get(doc["ticker"], doc["ticker"]), llm, lexicon, qe, run_id,
                                     vkey, stages["extract"].get("passages_per_call", 6))
            conn.commit()
            extracted_tickers.add(doc["ticker"])
    stats["extract"] = {"llm_calls": llm.calls, "reused": llm.cached}

    jcfg = stages["judge"]
    j = judge.Judge(conn, jcfg, run_id, embedder)
    for ticker in sorted(extracted_tickers):
        boilerplate.apply(conn, ticker)
        scope.apply(conn, ticker)
        for item in ddb.for_judging(conn, ticker, jcfg["model"], jcfg["prompt_version"]):
            if not judge.reuse_decision(conn, item, jcfg["model"], jcfg["prompt_version"], cfg.get("repeats", {})):
                ddb.set_judgment(conn, item["id"], j(item, names.get(ticker, ticker)).model_dump(),
                                 jcfg["model"], jcfg["prompt_version"])
            conn.commit()
    stats["judge"] = {"llm_calls": j.llm.calls, "reused": j.llm.cached}

    lcfg = stages["link"]
    linker = link.Linker(conn, StructuredLLM(conn, "link", lcfg, link.LinkDecision, run_id), lcfg, embedder, run_id)
    for ticker in sorted(extracted_tickers):
        linker.link_company(ticker)
    stats["link"] = {"llm_calls": linker.llm.calls, "reused": linker.llm.cached}

    teg_tickers = sorted({d.ticker for d in answers.documents if d.time_measurements})
    kpi = next((k for k in definitions.load_all().values() if k["method"] == "measurement"), None)
    if kpi and teg_tickers:
        mcfg = stages["measure"]
        mllm = StructuredLLM(conn, "measure", mcfg, measure.MeasureAnswer, run_id)
        for ticker in teg_tickers:
            measure.measure_company(conn, kpi, ticker, names.get(ticker, ticker), mllm, qe, run_id,
                                    mcfg.get("passages_per_company", 30))
            conn.commit()
        stats["measure"] = {"llm_calls": mllm.calls, "reused": mllm.cached}
    runs.finish_run(conn, run_id)
    conn.commit()
    return stats


# --- scoring ----------------------------------------------------------------------------------


def _outputs(conn, doc_id: int) -> list[dict]:
    """Every current disclosure the extractor produced for the document."""
    return conn.execute("SELECT * FROM disclosures WHERE document_id = %s AND superseded_by_run_id IS NULL "
                        "ORDER BY id", (doc_id,)).fetchall()


def _final(d: dict) -> bool:
    """True when the disclosure reaches pages and KPIs without a human check."""
    return (d["quote_verified"] and d["disclosure_type"] != "risk_boilerplate"
            and d["review_status"] != "rejected" and d["judge_verdict"] != "drop")


def _label_of(labels: list[dict], outputs: list[dict]) -> dict[int, int]:
    """Output index -> label index. One-to-one first; then an output left over whose text
    matches an already matched label is a repeat of the same sentence (a document can state
    it twice), so it belongs to that label too instead of counting as an error."""
    pairs = match(labels, outputs)
    owner = {j: i for i, j, _ in pairs}
    for j, out in enumerate(outputs):
        if j not in owner:
            i = next((i for i in owner.values() if quotes_match(labels[i]["quote"], out["exact_quote"])), None)
            if i is not None:
                owner[j] = i
    return owner


def _score(labels: list[dict], outputs: list[dict]) -> tuple[dict, list[tuple[dict, dict]], list, list]:
    owner = _label_of(labels, outputs)
    matched_l = set(owner.values())
    tp = sum(1 for i in matched_l if not labels[i].get("optional"))
    fn_items = [labels[i] for i in range(len(labels)) if i not in matched_l and not labels[i].get("optional")]
    fp_items = [outputs[j] for j in range(len(outputs)) if j not in owner]
    pairs = [(labels[i], outputs[j]) for j, i in owner.items()]
    return metrics.prf(tp, len(fp_items), len(fn_items)), pairs, fn_items, fp_items


def extraction(conn: psycopg.Connection, answers: AnswerSet) -> dict:
    tp = fp = fn = 0
    ftp = ffp = ffn = 0
    type_ok = scope_ok = amount_ok = amount_n = 0
    verified = produced = 0
    pairs_all, misses, extras, final_extras = [], [], [], []
    for d in answers.documents:
        if not d.label_disclosures:
            continue
        doc = _document(conn, d.raw_path)
        outs = _outputs(conn, doc["id"])
        produced += len(outs)
        verified += sum(o["quote_verified"] for o in outs)
        extracted = [o for o in outs if o["quote_verified"] and o["disclosure_type"] != "risk_boilerplate"]
        score, pairs, fn_items, fp_items = _score(d.disclosures, extracted)
        tp, fp, fn = tp + score["tp"], fp + score["fp"], fn + score["fn"]
        pairs_all += pairs
        misses += [f"{d.raw_path}: {x['quote'][:110]}" for x in fn_items]
        extras += [f"{d.raw_path}: {x['exact_quote'][:110]}" for x in fp_items]
        final = [o for o in extracted if _final(o)]
        fscore, _, _, ffp_items = _score(d.disclosures, final)
        ftp, ffp, ffn = ftp + fscore["tp"], ffp + fscore["fp"], ffn + fscore["fn"]
        final_extras += [f"{d.raw_path}: {x['exact_quote'][:110]}" for x in ffp_items]
    type_wrong, scope_wrong = [], []
    for lab, out in pairs_all:
        type_ok += lab["type"] == out["disclosure_type"]
        if lab["type"] != out["disclosure_type"]:
            type_wrong.append(f"label {lab['type']}, got {out['disclosure_type']}: {out['exact_quote'][:140]}")
        scope_ok += (lab.get("scope") or out["scope"]) == out["scope"]
        if (lab.get("scope") or out["scope"]) != out["scope"]:
            scope_wrong.append(f"label {lab['scope']}, got {out['scope']}: {out['exact_quote'][:140]}")
        if lab.get("amount"):
            amount_n += 1
            amount_ok += (out["amount_value"] == lab["amount"].get("value")
                          and (out["amount_unit"] or "").upper() == str(lab["amount"].get("unit", "")).upper())
    n = len(pairs_all)
    return {
        "extractor": metrics.prf(tp, fp, fn),
        "after_rules_and_judge": metrics.prf(ftp, ffp, ffn),
        "type_accuracy": metrics.rate(type_ok, n),
        "scope_accuracy": metrics.rate(scope_ok, n),
        "amount_accuracy": metrics.rate(amount_ok, amount_n),
        "quote_check_failures": metrics.rate(produced - verified, produced),
        "missed": misses, "not_in_labels": extras, "reached_pages_unlabeled": final_extras,
        "type_wrong": type_wrong, "scope_wrong": scope_wrong,
    }


def judge_eval(conn: psycopg.Connection, answers: AnswerSet) -> dict:
    """Over every extracted item the judge saw: real (matches a required label) or not."""
    kept_real = dropped_real = kept_bad = dropped_bad = 0
    leaks, false_drops = [], []
    for d in answers.documents:
        if not d.label_disclosures:
            continue
        doc = _document(conn, d.raw_path)
        judged = [o for o in _outputs(conn, doc["id"]) if o["judge_verdict"] and o["disclosure_type"] != "risk_boilerplate"]
        status = {j: "optional" if d.disclosures[i].get("optional") else "real"
                  for j, i in _label_of(d.disclosures, judged).items()}
        for j, o in enumerate(judged):
            kind = status.get(j, "bad")
            if kind == "optional":
                continue
            kept = o["judge_verdict"] == "keep"
            if kind == "real":
                kept_real += kept
                dropped_real += not kept
                if not kept:
                    false_drops.append(f"{o['exact_quote'][:110]} -> {o['judge_problem']}: {o['judge_reason'][:120]}")
            else:
                kept_bad += kept
                dropped_bad += not kept
                if kept:
                    leaks.append(o["exact_quote"][:140])
    return {
        "confusion": {"real_kept": kept_real, "real_dropped": dropped_real, "bad_kept": kept_bad, "bad_dropped": dropped_bad},
        "catch_rate": metrics.rate(dropped_bad, dropped_bad + kept_bad),
        "false_drop_rate": metrics.rate(dropped_real, dropped_real + kept_real),
        "leaks": leaks, "false_drops": false_drops,
    }


def linking(conn: psycopg.Connection, answers: AnswerSet) -> dict:
    label_group, system_group = {}, {}
    for d in answers.documents:
        if not d.label_disclosures:
            continue
        doc = _document(conn, d.raw_path)
        outs = [o for o in _outputs(conn, doc["id"]) if _final(o)]
        for j, i in _label_of(d.disclosures, outs).items():
            o = outs[j]
            key = o["id"]
            label_group[key] = d.disclosures[i].get("initiative") or f"single-{key}"
            system_group[key] = idb.resolve(conn, o["initiative_id"]) if o["initiative_id"] else f"single-{key}"
    result = metrics.pairwise(label_group, system_group)
    result["note"] = "pairs among labeled disclosures that reached pages; unlabeled programs count as their own group"
    return result


def _teg_doc(doc: LabeledDocument) -> bool:
    return bool(doc.time_measurements)


def teg(conn: psycopg.Connection, answers: AnswerSet) -> dict:
    tp = fp = fn = 0
    fields = {"before": [0, 0], "after": [0, 0], "reduction": [0, 0], "time_type": [0, 0]}
    misses, extras = [], []
    for d in answers.documents:
        if not _teg_doc(d):
            continue
        doc = _document(conn, d.raw_path)
        outs = conn.execute("SELECT * FROM time_measurements WHERE document_id = %s AND superseded_by_run_id IS NULL",
                            (doc["id"],)).fetchall()
        score, pairs, fn_items, fp_items = _score(d.time_measurements, outs)
        tp, fp, fn = tp + score["tp"], fp + score["fp"], fn + score["fn"]
        misses += [f"{d.raw_path}: {x['quote'][:110]}" for x in fn_items]
        extras += [f"{d.raw_path}: {x['exact_quote'][:110]}" for x in fp_items]
        for lab, out in pairs:
            for side in ("before", "after"):
                if lab.get(side):
                    want = lab[side]
                    fields[side][1] += 1
                    fields[side][0] += (out[f"{side}_value"] == want.get("value")
                                        and (out[f"{side}_unit"] or "").rstrip("s") == str(want.get("unit", "")).rstrip("s")
                                        and (out[f"{side}_bound"] or "exact") == want.get("bound", "exact"))
            if lab.get("reduction"):
                fields["reduction"][1] += 1
                fields["reduction"][0] += out["reduction_value"] == lab["reduction"].get("value")
            fields["time_type"][1] += 1
            fields["time_type"][0] += out["time_type"] == lab["time_type"]
    return {"measurements": metrics.prf(tp, fp, fn),
            **{f"{k}_accuracy": metrics.rate(v[0], v[1]) for k, v in fields.items()},
            "missed": misses, "not_in_labels": extras}


def criteria(answers: AnswerSet) -> dict:
    if not answers.criteria:
        return {"note": "no labeled criterion scores yet (criteria: [] in the answer set); "
                        "scoring (G4) and the criterion check (G5) are reported once they are labeled"}
    return {"note": "criterion labels found but not yet scored"}
