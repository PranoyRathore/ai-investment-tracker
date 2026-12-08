"""The whole system in one command: download, ingest, analyse.

    python -m agentic_ai.pipeline                       # every company, every step
    python -m agentic_ai.pipeline --tickers TRV UNH     # only these companies
    python -m agentic_ai.pipeline --skip download       # no new downloads; process what's in data/raw/
    python -m agentic_ai.pipeline --only analyse        # just the analysis
    python -m agentic_ai.pipeline --estimate            # download and ingest, then count the extraction
                                                        # calls analysis would make, without making them

Steps, in order:
  1. download  SEC filings and earnings call transcripts into data/raw/ (data_pipeline.run)
  2. ingest    chunk and embed every new file, apply invalid_documents (ingestion.watch --once)
  3. analyse   the KPI flow, then the disclosure flow for earnings calls, 10-Ks, 10-Qs and 8-Ks
               (analysis.run), most valuable first so a stop part-way leaves the most useful results

Every step skips work already done and every LLM answer is cached, so after a failure (a network
error, API credits used up) running the same command again continues where it stopped. Logs go to
logs/pipeline_run.log.
"""

import argparse
import logging
import sys
import time

log = logging.getLogger("agentic_ai.pipeline")

STEPS = ["download", "ingest", "analyse"]
DOC_TYPE_ORDER = ["earnings_call", "10-K", "10-Q", "8-K"]


def analysis_runs(tickers: list[str] | None) -> list[list[str]]:
    """The analysis.run invocations, in order: KPIs first, then disclosures by document type."""
    scope = ["--tickers", *tickers] if tickers else []
    return [["--flow", "kpis", *scope]] + [
        ["--flow", "disclosures", "--doc-types", doc_type, *scope] for doc_type in DOC_TYPE_ORDER]


def download(tickers: list[str] | None, estimate: bool) -> None:
    from agentic_ai.data_pipeline import run as data_pipeline

    data_pipeline.main(["--tickers", *tickers] if tickers else [])


def ingest(tickers: list[str] | None, estimate: bool) -> None:
    from agentic_ai.ingestion.watch import Worker

    Worker(tickers=tickers, once=True, analyse=False).run()


def analyse(tickers: list[str] | None, estimate: bool) -> None:
    from agentic_ai.analysis import run as analysis

    if estimate:
        analysis.main(["--stage", "find", *(["--tickers", *tickers] if tickers else [])])
        return
    for argv in analysis_runs(tickers):
        log.info("-- analysis %s", " ".join(argv))
        analysis.main(argv)


STEP_FUNCTIONS = {"download": download, "ingest": ingest, "analyse": analyse}


def run(steps: list[str], tickers: list[str] | None = None, estimate: bool = False) -> int:
    """Run the steps in order and stop at the first failure. Returns a process exit code."""
    for step in steps:
        log.info("== %s", step)
        started = time.monotonic()
        try:
            STEP_FUNCTIONS[step](tickers, estimate)
        except KeyboardInterrupt:
            log.warning("stopped during %s; finished work is saved. Run the same command to continue.", step)
            return 130
        except Exception:  # noqa: BLE001 - report the step, keep the traceback, stop cleanly
            log.exception("%s failed; finished work is saved. Run the same command to continue.", step)
            return 1
        log.info("== %s done in %.1f minutes", step, (time.monotonic() - started) / 60)
    log.info("pipeline finished: %s", ", ".join(steps))
    return 0


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Download, ingest and analyse, in one command.")
    parser.add_argument("--tickers", nargs="+", help="Only these companies (default: all in configs/pipeline.yaml)")
    parser.add_argument("--skip", nargs="+", choices=STEPS, default=[], help="Leave out these steps")
    parser.add_argument("--only", nargs="+", choices=STEPS, help="Run only these steps")
    parser.add_argument("--estimate", action="store_true",
                        help="Count the extraction calls analysis would make instead of making them")
    args = parser.parse_args(argv)

    from agentic_ai.ingestion.watch import setup_logging

    # One log for the whole run. Set up first, so the steps' own logging setup adds nothing; it
    # also keeps httpx's request URLs (which contain the Alpha Vantage key) out of the log.
    setup_logging("pipeline_run.log")
    steps = [s for s in STEPS if (not args.only or s in args.only) and s not in args.skip]
    tickers = [t.upper() for t in args.tickers] if args.tickers else None
    sys.exit(run(steps, tickers, args.estimate))


if __name__ == "__main__":
    main()
