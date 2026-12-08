"""Download SEC filings and earnings call transcripts for the companies in
configs/pipeline.yaml. Safe to re-run: finished documents are skipped, so a run that
stops at the Alpha Vantage daily limit picks up where it left off next time.

    python -m agentic_ai.data_pipeline.run [--tickers AAPL MSFT]
        [--only sec|transcripts|reprocess|exhibits]
"""

import argparse
import csv
import json
import logging
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import httpx

from agentic_ai.config import ROOT, company_details, load_config
from agentic_ai.data_pipeline import edgar, filing_text, transcripts
from agentic_ai.data_pipeline.http import describe_error
from agentic_ai.fileio import atomic_write_text, replace_file

RAW_DIR = ROOT / "data" / "raw"
PROCESSED_DIR = ROOT / "data" / "processed"
LOG_DIR = ROOT / "logs"
INDEX_FIELDS = [
    "ticker", "cik", "doc_type", "form", "period", "filing_date", "accession",
    "source_url", "raw_path", "text_path", "status", "fetched_at",
]  # fmt: skip
RETRY_AFTER = timedelta(days=7)  # re-check recent quarters that had no transcript yet

log = logging.getLogger("agentic_ai.data_pipeline")


def _key(row: dict) -> tuple:
    return (row["ticker"], row["doc_type"], row["accession"] or row["period"])


def _index_path() -> Path:
    return PROCESSED_DIR / "index.csv"


def load_index() -> dict[tuple, dict]:
    path = _index_path()
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        return {_key(row): row for row in csv.DictReader(f)}


def save_index(index: dict[tuple, dict]) -> None:
    path = _index_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=INDEX_FIELDS)
        writer.writeheader()
        for key in sorted(index):
            writer.writerow(index[key])
    replace_file(tmp, path)


def _write(path: Path, content: str) -> str:
    atomic_write_text(path, content)
    return path.relative_to(ROOT).as_posix()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _save_filing_text(text_path: Path, documents: list[tuple[str, str]], form: str) -> str:
    """Write a filing's text and, beside it, the sections that are character ranges of it."""
    text, sections = filing_text.parse_filing(documents, form)
    _write(text_path.with_suffix(".sections.json"), json.dumps(sections, indent=1))
    return _write(text_path, text)


def _filing_rows(tickers: list[str], index: dict) -> list[dict]:
    return [
        row
        for row in index.values()
        if row["doc_type"] == "filing" and row["ticker"] in tickers and row["status"] == "ok"
    ]


def _raw_prefix(row: dict) -> str:
    """What all of a filing's raw file names start with."""
    return Path(row["raw_path"]).name.split("__", 1)[0] + "__"


def _rebuild_filing(row: dict) -> bool:
    """Rebuild one filing's text and section files from its raw files. If it can't be
    parsed, its existing files stay and this returns False."""
    primary = ROOT / row["raw_path"]
    exhibits = sorted(p for p in primary.parent.glob(f"{_raw_prefix(row)}*") if p != primary)
    try:
        documents = [
            (p.name.split("__", 1)[1], p.read_text(encoding="utf-8")) for p in [primary, *exhibits]
        ]
        _save_filing_text(ROOT / row["text_path"], documents, row["form"])
    except Exception as e:
        log.warning("%s %s: could not reprocess (%s)", row["ticker"], row["accession"], e)
        return False
    return True


def reprocess_filings(tickers: list[str], index: dict) -> int:
    """Rebuild filings' text and section files from the raw files, with no downloads.
    Returns how many were rewritten."""
    return sum(_rebuild_filing(row) for row in _filing_rows(tickers, index))


def collect_missing_exhibits(tickers: list[str], cfg: dict, index: dict) -> int:
    """Apply the configured exhibit rule to filings already collected: download any exhibit
    that's missing and rebuild that filing. Returns how many filings gained an exhibit."""
    updated = 0
    for row in _filing_rows(tickers, index):
        raw_dir = (ROOT / row["raw_path"]).parent
        prefix = _raw_prefix(row)
        cik, accession = int(row["cik"]), row["accession"]
        try:
            names = edgar.list_exhibits(cik, row["form"], accession, cfg.get("exhibits"))
            missing = [name for name in names if not (raw_dir / f"{prefix}{name}").exists()]
            for name in missing:
                _write(raw_dir / f"{prefix}{name}", edgar.download_document(cik, accession, name))
        except httpx.HTTPError as e:
            log.warning("%s %s: exhibit check failed (%s)", row["ticker"], accession, describe_error(e))
            continue
        if missing and _rebuild_filing(row):
            log.info("%s %s: added %s", row["ticker"], accession, ", ".join(missing))
            updated += 1
    return updated


def collect_filings(ticker: str, cfg: dict, since: date, index: dict) -> int:
    """Download new filings for one company. Returns how many were saved."""
    cik = edgar.get_cik(ticker, RAW_DIR / "sec" / "company_tickers.json")
    filings = edgar.list_filings(cik, cfg["forms"], since, cfg.get("eight_k_items"))
    log.info("%s (CIK %d): %d matching filings since %s", ticker, cik, len(filings), since)
    saved = 0
    for filing in filings:
        accession = filing["accessionNumber"]
        stem = f"{filing['form']}_{filing['filingDate']}_{accession}".replace("/", "-")
        text_path = PROCESSED_DIR / "sec" / ticker / f"{stem}.txt"
        if (ticker, "filing", accession) in index and text_path.exists():
            continue
        try:
            docs = edgar.download_filing(cik, filing, cfg.get("exhibits"))
        except httpx.HTTPError as e:
            log.warning(
                "%s %s %s: download failed (%s)", ticker, filing["form"], accession, describe_error(e)
            )
            continue
        raw_dir = RAW_DIR / "sec" / ticker
        raw_paths = [_write(raw_dir / f"{stem}__{name}", html) for name, html in docs]
        try:
            saved_text = _save_filing_text(text_path, docs, filing["form"])
        except Exception as e:  # one unreadable filing shouldn't stop the company's run
            log.warning("%s %s %s: could not parse (%s)", ticker, filing["form"], accession, e)
            continue
        folder = edgar.ARCHIVES_URL.format(cik=cik, accession=accession.replace("-", ""))
        row = {
            "ticker": ticker,
            "cik": cik,
            "doc_type": "filing",
            "form": filing["form"],
            "period": filing.get("reportDate", ""),
            "filing_date": filing["filingDate"],
            "accession": accession,
            "source_url": f"{folder}/{filing['primaryDocument']}",
            "raw_path": raw_paths[0],
            "text_path": saved_text,
            "status": "ok",
            "fetched_at": _now(),
        }
        index[_key(row)] = row
        saved += 1
        log.info("%s: saved %s filed %s", ticker, filing["form"], filing["filingDate"])
    return saved


def _needs_fetch(row: dict | None, quarter: str, today: date) -> bool:
    if row is None:
        return True
    if row["status"] == "ok":
        return False
    # No transcript last time. Old quarters won't change; recent ones may not have
    # been published yet, so look again once in a while.
    recent = quarter >= transcripts.quarter_of(today - timedelta(days=365))
    last_try = datetime.fromisoformat(row["fetched_at"])
    return recent and datetime.now(timezone.utc) - last_try > RETRY_AFTER


def collect_transcripts(
    tickers: list[str], quarters: list[str], max_requests: int, index: dict, today: date
) -> int:
    """Fetch missing transcripts, newest quarters first, within the request budget.
    Returns how many were saved."""
    pending = [
        (ticker, quarter)
        for quarter in reversed(quarters)
        for ticker in tickers
        if _needs_fetch(index.get((ticker, "transcript", quarter)), quarter, today)
    ]
    log.info("Transcripts: %d to fetch, budget %d request(s)", len(pending), max_requests)
    details = company_details()
    saved = 0
    for i, (ticker, quarter) in enumerate(pending):
        if i >= max_requests:
            log.info("Request budget reached; %d transcript(s) left for next run", len(pending) - i)
            break
        try:
            data = transcripts.fetch_transcript(ticker, quarter)
        except transcripts.RateLimited as e:
            log.warning("Alpha Vantage limit hit (%s); %d transcript(s) left", e, len(pending) - i)
            break
        except (httpx.HTTPError, ValueError) as e:
            log.warning("%s %s: transcript request failed (%s)", ticker, quarter, describe_error(e))
            continue
        row = {field: "" for field in INDEX_FIELDS}
        row.update(
            ticker=ticker,
            doc_type="transcript",
            form="earnings_call",
            period=quarter,
            source_url=f"{transcripts.AV_URL}?function=EARNINGS_CALL_TRANSCRIPT"
            f"&symbol={ticker}&quarter={quarter}",  # no apikey: this goes in the index
            fetched_at=_now(),
        )
        company = details.get(ticker, {})
        if data is not None and not transcripts.names_company(
                data, ticker, company.get("name", ticker), company.get("former_names") or []):
            # Not saved: the call is another company's. Recent quarters are retried later.
            row["status"] = "wrong_company"
            log.warning("%s %s: transcript doesn't name the company; not saved", ticker, quarter)
        elif data is None:
            row["status"] = "not_available"
            log.info("%s %s: no transcript available", ticker, quarter)
        else:
            raw = RAW_DIR / "transcripts" / ticker / f"{quarter}.json"
            text = PROCESSED_DIR / "transcripts" / ticker / f"{quarter}.txt"
            row.update(
                status="ok",
                raw_path=_write(raw, json.dumps(data, indent=2)),
                text_path=_write(text, transcripts.transcript_to_text(data)),
            )
            saved += 1
            log.info("%s %s: saved transcript", ticker, quarter)
        index[_key(row)] = row
        save_index(index)
    return saved


STATUS_MARKS = {"ok": "✓", "not_available": "✗", "wrong_company": "!", None: "·"}


def write_transcript_status(
    tickers: list[str], quarters: list[str], index: dict, saved_this_run: int | None
) -> Path:
    """Rewrite logs/transcripts_status.md: which transcripts we have, per company and quarter."""
    status = {
        (t, q): (index.get((t, "transcript", q)) or {}).get("status") for t in tickers for q in quarters
    }
    have = sum(s == "ok" for s in status.values())
    missing = sum(s == "not_available" for s in status.values())
    pending = len(status) - have - missing
    run_note = "transcripts not run" if saved_this_run is None else f"{saved_this_run} new transcript(s)"

    lines = [
        "# Earnings call transcripts: status",
        "",
        f"Last updated: {datetime.now().strftime('%Y-%m-%d %H:%M')} ({run_note} in this run)",
        "",
        f"- Have: **{have}** of {len(status)}",
        f"- Not available at Alpha Vantage: {missing} (recent quarters are re-checked weekly)",
        f"- Not requested yet: {pending}",
        "",
        "Legend: ✓ = have it, ✗ = not available, ! = another company's call was returned (not saved), · = not requested yet",
        "",
        "| Quarter | " + " | ".join(tickers) + " | Have |",
        "|---|" + "---|" * len(tickers) + "---|",
    ]
    for q in reversed(quarters):
        marks = [STATUS_MARKS[status[(t, q)]] for t in tickers]
        count = sum(status[(t, q)] == "ok" for t in tickers)
        lines.append(f"| {q} | " + " | ".join(marks) + f" | {count}/{len(tickers)} |")
    totals = [str(sum(status[(t, q)] == "ok" for q in quarters)) for t in tickers]
    lines.append("| **Total** | " + " | ".join(totals) + f" | {have}/{len(status)} |")

    path = LOG_DIR / "transcripts_status.md"
    atomic_write_text(path, "\n".join(lines) + "\n")
    return path


def _setup_logging() -> None:
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[
            logging.StreamHandler(),
            logging.FileHandler(LOG_DIR / "pipeline.log", encoding="utf-8"),
        ],
    )
    # httpx logs every request URL at INFO, which would write the Alpha Vantage key to the log.
    logging.getLogger("httpx").setLevel(logging.WARNING)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Download SEC filings and earnings call transcripts."
    )
    parser.add_argument("--config", default="pipeline", help="Config name in configs/")
    parser.add_argument("--tickers", nargs="+", help="Override the company list in the config")
    parser.add_argument(
        "--only",
        choices=["sec", "transcripts", "status", "reprocess", "exhibits"],
        help="Run just one part (status: only rewrite logs/transcripts_status.md; "
        "reprocess: rebuild filing text from data/raw without downloading; "
        "exhibits: download configured exhibits missing from collected filings)",
    )
    args = parser.parse_args(argv)

    _setup_logging()
    cfg = load_config(args.config)
    tickers = [t.upper() for t in (args.tickers or cfg["companies"])]
    today = date.today()
    since = date(today.year - cfg.get("years_back", 5), today.month, min(today.day, 28))
    index = load_index()

    if args.only == "reprocess":
        log.info("SEC: rewrote text for %d filing(s)", reprocess_filings(tickers, index))

    if args.only == "exhibits":
        updated = collect_missing_exhibits(tickers, cfg["sec"], index)
        log.info("SEC: added exhibits to %d filing(s)", updated)

    if args.only in (None, "sec"):
        total = 0
        for ticker in tickers:
            try:
                total += collect_filings(ticker, cfg["sec"], since, index)
            except (httpx.HTTPError, ValueError) as e:
                log.error("%s: skipped (%s)", ticker, describe_error(e))
            save_index(index)
        log.info("SEC: saved %d new filing(s)", total)

    tcfg = cfg.get("transcripts", {})
    # Up to the last finished quarter (its call happens in the following weeks). Assumes
    # fiscal year = calendar year, which holds for all the insurers in configs/pipeline.yaml;
    # companies with offset fiscal years (e.g. Apple) would need a later end quarter.
    quarters = transcripts.quarters(since, today - timedelta(days=92))
    saved = None
    if args.only in (None, "transcripts") and tcfg.get("enabled", True):
        budget = tcfg.get("max_requests_per_run", 25)
        saved = collect_transcripts(tickers, quarters, budget, index, today)
        log.info("Transcripts: saved %d new transcript(s)", saved)

    status_path = write_transcript_status(tickers, quarters, index, saved)
    log.info("Transcript status: %s", status_path.relative_to(ROOT).as_posix())
    log.info("Index: %s", _index_path().relative_to(ROOT).as_posix())


if __name__ == "__main__":
    main()
