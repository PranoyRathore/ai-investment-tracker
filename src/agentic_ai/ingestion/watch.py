"""Background ingestion worker: file watcher plus catch-up scan.

    python -m agentic_ai.ingestion.watch            # run until stopped
    python -m agentic_ai.ingestion.watch --once     # scan, process everything, then exit
    python -m agentic_ai.ingestion.watch --once --tickers TRV UNH --no-embed

New files in data/raw/ are picked up by watchdog; files added while the worker was off are
found by the catch-up scan at startup and every 15 minutes.
"""

import argparse
import logging
import queue as stdlib_queue
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from agentic_ai.config import RAW_DIR, ROOT, cached_config
from agentic_ai.database import connection, documents, runs
from agentic_ai.ingestion import queue
from agentic_ai.ingestion.embed import QuotaExhausted, RateLimited, RateLimiter, get_embedder

log = logging.getLogger("agentic_ai.ingestion")


def wait_until_settled(path: Path, settle_seconds: float, timeout: float = 600) -> bool:
    """Wait until the file's size stops changing, so a half-written file is never read."""
    deadline = time.monotonic() + timeout
    last = -1
    while time.monotonic() < deadline:
        try:
            size = path.stat().st_size
        except FileNotFoundError:
            return False
        if size == last:
            return True
        last = size
        time.sleep(settle_seconds)
    return False


class _Handler:
    """watchdog event handler that queues watched files."""

    def __init__(self, paths: "stdlib_queue.Queue[Path]"):
        self.paths = paths

    def dispatch(self, event):
        if event.is_directory or event.event_type not in ("created", "modified", "moved"):
            return
        target = Path(getattr(event, "dest_path", "") or event.src_path)
        if queue.is_watched(target):
            self.paths.put(target)


def seconds_until_pacific_midnight() -> float:
    now = datetime.now(runs.PACIFIC)
    tomorrow = (now + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
    return (tomorrow - now).total_seconds()


class Worker:
    def __init__(self, tickers=None, embed=True, once=False, analyse=True):
        self.cfg = cached_config("ingestion")
        self.tickers = tickers
        self.once = once
        stages = tuple(self.cfg.get("automatic_stages", ["chunk", "embed"]))
        stages = stages if embed else tuple(s for s in stages if s != "embed")
        # The one-command pipeline runs analysis itself, for every document, after ingestion.
        self.stages = stages if analyse else tuple(s for s in stages if s != "analyse")
        self.embedder = get_embedder() if "embed" in self.stages else None
        emb = self.cfg["embedding"]
        self.limiter = RateLimiter(emb.get("per_minute", 100))
        self.budget = queue.Budget(emb)
        self.paths: stdlib_queue.Queue[Path] = stdlib_queue.Queue()
        self.paused_until = 0.0
        self.stop = threading.Event()
        # Analysis: new documents go through both workflows once ingestion has gone quiet.
        self.analysis = self.cfg.get("analysis") or {}
        self.analyse = "analyse" in self.stages and bool(self.analysis.get("documents_since"))
        if "analyse" in self.stages and not self.analyse:
            log.warning("analysis is listed in automatic_stages but analysis.documents_since isn't set; skipping it")
        self.last_activity = float("-inf")
        self.analysis_paused_until = 0.0

    def _in_scope(self, doc: dict) -> bool:
        return not self.tickers or doc.get("ticker") in self.tickers

    def handle_new_files(self, conn) -> None:
        index = None
        while True:
            try:
                path = self.paths.get_nowait()
            except stdlib_queue.Empty:
                return
            if not wait_until_settled(path, self.cfg.get("settle_seconds", 2)):
                continue
            index = index or queue.load_index()
            doc_id = queue.register(conn, path, index)
            conn.commit()
            if doc_id:
                self.last_activity = time.monotonic()
                log.info("new file: %s", queue.rel(path))

    def process_due(self, conn) -> int:
        """Process pending documents first (chunking is free), then embed chunked ones."""
        done = 0
        for statuses in (("pending",), ("chunked",)):
            if statuses == ("chunked",) and (self.embedder is None or time.time() < self.paused_until):
                continue
            # Chunk every pending file before embedding anything, so a slow or paused
            # embedding pass never holds back keyword search for new files.
            stages = tuple(s for s in self.stages if s != "embed") if statuses == ("pending",) else self.stages
            while not self.stop.is_set():
                batch = [d for d in documents.due(conn, statuses, limit=200) if self._in_scope(d)]
                conn.commit()
                if not batch:
                    break
                progressed = False
                for doc in batch:
                    try:
                        status = queue.process(conn, doc, self.embedder, self.limiter, self.budget,
                                               stages)
                    except QuotaExhausted as e:
                        wait = seconds_until_pacific_midnight()
                        log.warning("daily embedding quota reached (%s); pausing embedding for "
                                    "%.1f hours. Documents stay chunked and keyword-searchable.",
                                    e, wait / 3600)
                        self.paused_until = time.time() + wait
                        return done
                    except RateLimited as e:
                        log.warning("rate limited (%s); waiting a minute", e)
                        time.sleep(60)
                        continue
                    if status != doc["status"]:
                        progressed = True
                        done += 1
                        self.last_activity = time.monotonic()
                        log.info("%s %s %s -> %s", doc["ticker"], doc["doc_type"],
                                 doc["file_name"], status)
                if not progressed:
                    break
        return done

    def analyse_due(self, conn) -> int:
        """Run both analysis workflows on documents that arrived since `documents_since`.
        Waits until no file has arrived or changed status for `quiet_minutes`, so a batch of
        downloads is analysed together. A failure (an API error, credits used up) pauses
        analysis for `retry_minutes`; the documents stay waiting and nothing is lost."""
        if not self.analyse or time.time() < self.analysis_paused_until:
            return 0
        quiet = self.analysis.get("quiet_minutes", 10) * 60
        if not self.once and time.monotonic() - self.last_activity < quiet:
            return 0
        from agentic_ai.analysis import run as analysis   # imports this module, so not at the top

        docs = [d for d in analysis.awaiting_analysis(conn, self.analysis["documents_since"])
                if self._in_scope(d)]
        conn.commit()
        if not docs:
            return 0
        docs = docs[: self.analysis.get("max_documents_per_pass", 20)]
        log.info("analysing %d new document(s): %s", len(docs),
                 ", ".join(f"{d['ticker']} {d['doc_type']} {d['fiscal_period']}" for d in docs))
        try:
            result = analysis.analyse_documents(conn, docs, self.embedder)
        except Exception as e:  # noqa: BLE001 - the worker keeps ingesting; analysis is retried
            conn.rollback()
            wait = self.analysis.get("retry_minutes", 60)
            log.exception("analysis failed (%s: %s); trying again in %d minutes", type(e).__name__, e, wait)
            self.analysis_paused_until = time.time() + wait * 60
            return 0
        log.info("analysis done: %s", result)
        return len(docs)

    def run(self) -> None:
        with connection.connect() as conn:
            connection.run_migrations(conn)
            queue.sync_companies(conn)
            if self.embedder is not None:
                queue.reset_other_model_vectors(conn, self.embedder.model)
            result = queue.catch_up(conn, self.tickers)
            log.info("catch-up scan: %s", result)
            observer = None
            if not self.once:
                observer = self._start_observer()
            last_scan = time.monotonic()
            interval = self.cfg.get("scan_interval_minutes", 15) * 60
            try:
                while not self.stop.is_set():
                    self.handle_new_files(conn)
                    self.process_due(conn)
                    self.analyse_due(conn)
                    if self.once:
                        break
                    if time.monotonic() - last_scan >= interval:
                        log.info("catch-up scan: %s", queue.catch_up(conn, self.tickers))
                        last_scan = time.monotonic()
                    self.stop.wait(2)
            finally:
                if observer:
                    observer.stop()
                    observer.join(timeout=5)
            log.info("document status: %s", documents.status_counts(conn))

    def _start_observer(self):
        from watchdog.observers import Observer

        observer = Observer()
        handler = _Handler(self.paths)
        observer.schedule(handler, str(RAW_DIR), recursive=True)
        observer.start()
        log.info("watching %s", RAW_DIR.relative_to(ROOT).as_posix())
        return observer


def setup_logging(name: str) -> None:
    log_dir = ROOT / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(log_dir / name, encoding="utf-8")],
    )
    for noisy in ("httpx", "watchdog", "google_genai", "urllib3"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="Chunk, embed and store new files in data/raw/.")
    parser.add_argument("--once", action="store_true", help="Process everything once, then exit")
    parser.add_argument("--tickers", nargs="+", help="Only these companies")
    parser.add_argument("--no-embed", action="store_true", help="Chunk only; skip embedding")
    args = parser.parse_args(argv)
    setup_logging("ingestion.log")
    tickers = [t.upper() for t in args.tickers] if args.tickers else None
    worker = Worker(tickers=tickers, embed=not args.no_embed, once=args.once)
    try:
        worker.run()
    except KeyboardInterrupt:
        log.info("stopped")


if __name__ == "__main__":
    main()
