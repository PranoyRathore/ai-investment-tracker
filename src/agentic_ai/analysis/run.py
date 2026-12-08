"""Analysis pipeline command line. Runs one flow, one stage or all of them.

    python -m agentic_ai.analysis.run --flow disclosures --tickers TRV UNH
    python -m agentic_ai.analysis.run --flow disclosures --stage find      # no LLM: candidate counts
    python -m agentic_ai.analysis.run --flow disclosures --stage extract --doc-types earnings_call
    python -m agentic_ai.analysis.run --flow kpis --tickers TRV --years 2025
    python -m agentic_ai.analysis.run --flow kpis --stage calculate

Disclosure flow stages: find, extract, judge (second check on each disclosure), link,
timeline, learn (adds new program names to the search terms). KPI flow stages: assess,
check (second check on criterion scores), measure, calculate. Every LLM answer is cached
by its input, model and prompt version, so running a stage twice makes no new LLM calls.
"""

import argparse
import logging
import re
from pathlib import Path

import yaml

from agentic_ai.analysis.disclosures import boilerplate, extract, judge, link, scope, timeline
from agentic_ai.analysis.kpi_evidence import assess, check, measure
from agentic_ai.analysis.llm import StructuredLLM
from agentic_ai.analysis.search import QueryEmbedder
from agentic_ai.config import ROOT, company_details, load_config
from agentic_ai.database import connection, documents, runs
from agentic_ai.database import disclosures as ddb
from agentic_ai.fileio import atomic_write_text
from agentic_ai.ingestion.embed import get_embedder
from agentic_ai.ingestion.watch import setup_logging
from agentic_ai.kpis import calculate, definitions

log = logging.getLogger("agentic_ai.analysis")
DISCLOSURE_STAGES = ["extract", "judge", "link", "timeline"]
KPI_STAGES = ["assess", "check", "measure", "calculate"]


class Context:
    def __init__(self, conn, args, embedder=None):
        self.conn, self.args = conn, args
        self.cfg = load_config("extraction")
        self.names = {t: d["name"] for t, d in company_details().items()}
        if embedder is not None:          # the ingestion worker passes the model it already loaded
            self.embedder = embedder
        else:
            self.embedder = None if args.no_semantic else _try_embedder()
        self.qe = QueryEmbedder(self.embedder) if self.embedder else None
        known = {c["ticker"] for c in documents.list_companies(conn)}
        self.tickers = [t.upper() for t in (args.tickers or sorted(known))]

    def documents(self, ticker: str) -> list[dict]:
        docs = documents.list_for_company(self.conn, ticker)
        if self.args.doc_types:
            docs = [d for d in docs if d["doc_type"] in self.args.doc_types]
        if self.args.periods:
            docs = [d for d in docs if d["fiscal_period"] and d["fiscal_period"][:4] in self.args.periods]
        if getattr(self.args, "doc_ids", None):
            docs = [d for d in docs if d["id"] in self.args.doc_ids]
        return docs[: self.args.limit_docs] if self.args.limit_docs else docs


def _try_embedder():
    try:
        return get_embedder()
    except Exception as e:  # noqa: BLE001 - keyword search still works
        log.warning("embedding unavailable (%s); searches will be keyword only", e)
        return None


def _llm(ctx: Context, stage: str, schema, run_id: int) -> StructuredLLM:
    return StructuredLLM(ctx.conn, stage, ctx.cfg["stages"][stage], schema, run_id)


def run_find(ctx: Context) -> None:
    lexicon = extract.load_lexicon()
    total = 0
    for ticker in ctx.tickers:
        n = sum(len(extract.candidates(ctx.conn, d["id"], lexicon, ctx.qe)) for d in ctx.documents(ticker))
        ctx.conn.commit()
        per_call = ctx.cfg["stages"]["extract"].get("passages_per_call", 6)
        log.info("%s: %d candidate passages (about %d LLM calls)", ticker, n, -(-n // per_call))
        total += n
    log.info("total: %d candidate passages", total)


def run_extract(ctx: Context) -> None:
    stage_cfg = ctx.cfg["stages"]["extract"]
    lexicon = extract.load_lexicon()
    vkey = extract.version_key(stage_cfg, lexicon)
    run_id = runs.start_run(ctx.conn, "extract", stage_cfg["model"], stage_cfg["prompt_version"], ctx.tickers)
    llm = _llm(ctx, "extract", extract.ExtractionAnswer, run_id)
    error = None
    try:
        for ticker in ctx.tickers:
            for doc in ctx.documents(ticker):
                if runs.stage_done(ctx.conn, doc["id"], "extract", vkey) and not ctx.args.force:
                    continue
                result = extract.extract_document(
                    ctx.conn, doc, ctx.names.get(ticker, ticker), llm, lexicon, ctx.qe, run_id, vkey,
                    stage_cfg.get("passages_per_call", 6))
                ctx.conn.commit()
                log.info("%s %s %s: %s", ticker, doc["doc_type"], doc["fiscal_period"], result)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        ctx.conn.rollback()
        runs.finish_run(ctx.conn, run_id, error)
        log.info("extract: %d LLM calls, %d answers reused", llm.calls, llm.cached)


def run_judge(ctx: Context) -> None:
    """Second check on every new disclosure, before linking so dropped items don't create
    initiatives. First, code rules mark filing boilerplate; then identical quotes reuse an
    earlier decision (a reviewer's, else the judge's); only the rest go to the LLM. Drops are
    hidden and go to the review queue; keeps need no review."""
    stage_cfg = ctx.cfg["stages"]["judge"]
    repeat_cfg = ctx.cfg.get("repeats", {})
    model, version = stage_cfg["model"], stage_cfg["prompt_version"]
    run_id = runs.start_run(ctx.conn, "judge", model, version, ctx.tickers)
    j = judge.Judge(ctx.conn, stage_cfg, run_id, ctx.embedder)
    error = None
    try:
        for ticker in ctx.tickers:
            marked = boilerplate.apply(ctx.conn, ticker)
            rescoped = scope.apply(ctx.conn, ticker)
            ctx.conn.commit()
            if rescoped:
                log.info("judge %s: scope set from the quote's words on %d disclosures", ticker, rescoped)
            counts = {"keep": 0, "drop": 0, "copied_review": 0, "copied_judge": 0}
            for d in ddb.for_judging(ctx.conn, ticker, model, version):
                copied = judge.reuse_decision(ctx.conn, d, model, version, repeat_cfg)
                if copied:
                    counts[f"copied_{copied}"] += 1
                    if copied == "judge":
                        counts[ddb.get(ctx.conn, d["id"])["judge_verdict"]] += 1
                else:
                    verdict = j(d, ctx.names.get(ticker, ticker))
                    ddb.set_judgment(ctx.conn, d["id"], verdict.model_dump(), model, version)
                    counts[verdict.verdict] += 1
                ctx.conn.commit()
            log.info("judge %s: %d marked boilerplate by rule; kept %d, dropped %d (sent to review); "
                     "%d copied from a reviewed identical quote, %d from a judged one",
                     ticker, marked, counts["keep"], counts["drop"], counts["copied_review"], counts["copied_judge"])
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        ctx.conn.rollback()
        runs.finish_run(ctx.conn, run_id, error)
        log.info("judge: %d LLM calls, %d answers reused, %d past decisions used as examples",
                 j.llm.calls, j.llm.cached, len(j.precedents))


def run_link(ctx: Context) -> None:
    stage_cfg = ctx.cfg["stages"]["link"]
    run_id = runs.start_run(ctx.conn, "link", stage_cfg["model"], stage_cfg["prompt_version"], ctx.tickers)
    llm = _llm(ctx, "link", link.LinkDecision, run_id)
    linker = link.Linker(ctx.conn, llm, stage_cfg, ctx.embedder, run_id)
    error = None
    try:
        for ticker in ctx.tickers:
            log.info("link: %s", linker.link_company(ticker))
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        ctx.conn.rollback()
        runs.finish_run(ctx.conn, run_id, error)


def run_timeline(ctx: Context) -> None:
    run_id = runs.start_run(ctx.conn, "timeline", tickers=ctx.tickers)
    for ticker in ctx.tickers:
        log.info("timeline: %s", timeline.build_company(ctx.conn, ticker, run_id))
    runs.finish_run(ctx.conn, run_id)


def run_learn(ctx: Context) -> None:
    """Add program names found during extraction to configs/ai_lexicon.learned.yaml, so earlier
    documents are searched again for them on the next extract run."""
    lexicon = extract.load_lexicon()
    known = {t.lower() for t in lexicon["terms"]}
    rows = ctx.conn.execute(
        "SELECT name, aliases FROM initiatives WHERE merged_into_id IS NULL AND review_status <> 'rejected'"
    ).fetchall()
    new = []
    for r in rows:
        for name in [r["name"], *(r["aliases"] or [])]:
            # Only proper program names (capitalized words), not generic descriptions.
            if re.search(r"[A-Z][a-z]+|\d", name or "") and len(name) <= 40 and name.lower() not in known \
                    and not re.fullmatch(r"(AI|ai) .*|.* (AI|ai)", name) and name[0].isupper() \
                    and sum(w[0].isupper() for w in name.split()) >= max(1, len(name.split()) - 1):
                new.append(name)
                known.add(name.lower())
    path = ROOT / "configs" / "ai_lexicon.learned.yaml"
    existing = (yaml.safe_load(path.read_text(encoding="utf-8")) or {}) if path.exists() else {}
    terms = list(dict.fromkeys([*(existing.get("terms") or []), *new]))
    atomic_write_text(path, "# Program names found during extraction (python -m agentic_ai.analysis.run --stage learn).\n"
                    "# Edit freely; terms here are searched like those in ai_lexicon.yaml.\n"
                    + yaml.safe_dump({"terms": terms}, allow_unicode=True, sort_keys=False))
    log.info("learn: %d new term(s): %s", len(new), ", ".join(new) or "none")


def _years_for(ctx: Context, ticker: str) -> list[str]:
    if ctx.args.years:
        return ctx.args.years
    row = ctx.conn.execute(
        "SELECT max(left(fiscal_period, 4)) AS y FROM documents WHERE ticker = %s AND doc_type = '10-K' "
        "AND status IN ('ready', 'chunked')", (ticker,)).fetchone()
    return [row["y"]] if row and row["y"] else []


def _kpis(ctx: Context, method: str | None = None) -> list[dict]:
    kpis = definitions.load_all()
    chosen = [kpis[k] for k in ctx.args.kpi] if ctx.args.kpi else list(kpis.values())
    return [k for k in chosen if method is None or k["method"] == method]


def run_assess(ctx: Context) -> None:
    stage_cfg = ctx.cfg["stages"]["assess"]
    run_id = runs.start_run(ctx.conn, "assess", stage_cfg["model"], stage_cfg["prompt_version"], ctx.tickers)
    llm = _llm(ctx, "assess", assess.CriterionAnswer, run_id)
    error = None
    try:
        for kpi in _kpis(ctx, "rubric"):
            for ticker in ctx.tickers:
                for year in _years_for(ctx, ticker):
                    result = assess.assess_company(
                        ctx.conn, kpi, ticker, ctx.names.get(ticker, ticker), year, llm, ctx.qe, run_id,
                        stage_cfg.get("passages_per_criterion", 8), only=ctx.args.criteria)
                    ctx.conn.commit()
                    log.info("assess %s: %s", kpi["id"], result)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        ctx.conn.rollback()
        runs.finish_run(ctx.conn, run_id, error)
        log.info("assess: %d LLM calls, %d answers reused", llm.calls, llm.cached)


def run_check(ctx: Context) -> None:
    stage_cfg = ctx.cfg["stages"]["check"]
    run_id = runs.start_run(ctx.conn, "check", stage_cfg["model"], stage_cfg["prompt_version"], ctx.tickers)
    llm = _llm(ctx, "check", check.CheckAnswer, run_id)
    error = None
    try:
        for kpi in _kpis(ctx, "rubric"):
            for ticker in ctx.tickers:
                for year in _years_for(ctx, ticker):
                    result = check.check_company(ctx.conn, kpi, ticker, ctx.names.get(ticker, ticker), year, llm,
                                                 ctx.qe, stage_cfg.get("passages_per_criterion", 8))
                    log.info("check %s: %s", kpi["id"], result)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        ctx.conn.rollback()
        runs.finish_run(ctx.conn, run_id, error)
        log.info("check: %d LLM calls, %d answers reused", llm.calls, llm.cached)


def run_measure(ctx: Context) -> None:
    stage_cfg = ctx.cfg["stages"]["measure"]
    run_id = runs.start_run(ctx.conn, "measure", stage_cfg["model"], stage_cfg["prompt_version"], ctx.tickers)
    llm = _llm(ctx, "measure", measure.MeasureAnswer, run_id)
    error = None
    try:
        for kpi in _kpis(ctx, "measurement"):
            for ticker in ctx.tickers:
                result = measure.measure_company(ctx.conn, kpi, ticker, ctx.names.get(ticker, ticker), llm,
                                                 ctx.qe, run_id, stage_cfg.get("passages_per_company", 30))
                ctx.conn.commit()
                log.info("measure %s: %s", kpi["id"], result)
    except Exception as e:
        error = f"{type(e).__name__}: {e}"
        raise
    finally:
        ctx.conn.rollback()
        runs.finish_run(ctx.conn, run_id, error)
        log.info("measure: %d LLM calls, %d answers reused", llm.calls, llm.cached)


def run_calculate(ctx: Context) -> None:
    run_id = runs.start_run(ctx.conn, "kpis", tickers=ctx.tickers)
    for kpi in _kpis(ctx):
        for ticker in ctx.tickers:
            results = calculate.calculate(ctx.conn, kpi, ticker, run_id)
            summary = [(r.get("fiscal_period") or r.get("workflow") or "-", r["status"],
                        r.get("value") if r.get("value") is not None else r.get("reason")) for r in results]
            log.info("calculate %s %s: %s", kpi["id"], ticker, summary)
    runs.finish_run(ctx.conn, run_id)


STAGES = {"find": run_find, "extract": run_extract, "judge": run_judge, "link": run_link, "timeline": run_timeline,
          "learn": run_learn, "assess": run_assess, "check": run_check, "measure": run_measure, "calculate": run_calculate}


AUTO_STAGE = "analysis"   # stage_progress row written once a new document has been through both flows


def options(**given) -> argparse.Namespace:
    """The command-line options with their defaults, for running stages from code."""
    return argparse.Namespace(**{**vars(_parser().parse_args([])), **given})


def awaiting_analysis(conn, since) -> list[dict]:
    """Embedded documents first seen on or after `since` that haven't been through both flows.
    Older documents are left to a manual run, so switching this on never starts a full run."""
    return conn.execute(
        "SELECT d.* FROM documents d WHERE d.is_current AND d.status = 'ready' AND d.first_seen_at >= %s "
        "AND NOT EXISTS (SELECT 1 FROM stage_progress s WHERE s.document_id = d.id AND s.stage = %s) "
        "ORDER BY d.id", (since, AUTO_STAGE)).fetchall()


def analyse_documents(conn, docs: list[dict], embedder=None) -> dict:
    """Put newly arrived documents through both workflows: the disclosure flow extracts from
    these documents only (judge, link and timeline then pick up what it found), and the KPI
    flow reruns for their companies, where cached answers make unchanged criteria free.
    The documents are marked done only after every stage succeeds, so a failed pass is
    retried in full and each stage skips what it already finished."""
    tickers = sorted({d["ticker"] for d in docs})
    ctx = Context(conn, options(tickers=tickers, doc_ids={d["id"] for d in docs}), embedder)
    for stage in DISCLOSURE_STAGES + KPI_STAGES:
        log.info("== stage %s for %s (%d new documents)", stage, ", ".join(tickers), len(docs))
        STAGES[stage](ctx)
    run_id = runs.start_run(conn, AUTO_STAGE, tickers=tickers)
    for d in docs:
        runs.mark_stage_done(conn, d["id"], AUTO_STAGE, "auto", run_id)
    runs.finish_run(conn, run_id)
    return {"documents": len(docs), "companies": tickers}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Run the analysis pipeline.")
    parser.add_argument("--flow", choices=["disclosures", "kpis", "all"], default="all")
    parser.add_argument("--stage", choices=list(STAGES), help="Run only this stage")
    parser.add_argument("--tickers", nargs="+")
    parser.add_argument("--doc-types", nargs="+", help="Only these document kinds (extract)")
    parser.add_argument("--periods", nargs="+", help="Only documents from these years, e.g. 2025 (extract)")
    parser.add_argument("--limit-docs", type=int, help="At most this many documents per company (extract)")
    parser.add_argument("--kpi", nargs="+", help="KPI ids (default: all in configs/kpis/)")
    parser.add_argument("--years", nargs="+", help="Fiscal years to assess (default: latest 10-K year)")
    parser.add_argument("--criteria", nargs="+", help="Only these rubric criteria (assess)")
    parser.add_argument("--no-semantic", action="store_true", help="Keyword search only; no embedding calls")
    parser.add_argument("--force", action="store_true", help="Re-run documents already done (answers stay cached)")
    return parser


def main(argv=None) -> None:
    args = _parser().parse_args(argv)
    setup_logging("analysis.log")

    if args.stage:
        stages = [args.stage]
    else:
        stages = {"disclosures": DISCLOSURE_STAGES, "kpis": KPI_STAGES}.get(args.flow,
                                                                          DISCLOSURE_STAGES + KPI_STAGES)
    with connection.connect() as conn:
        connection.run_migrations(conn)
        ctx = Context(conn, args)
        for stage in stages:
            log.info("== stage %s for %s", stage, ", ".join(ctx.tickers))
            STAGES[stage](ctx)


if __name__ == "__main__":
    main()
