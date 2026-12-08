"""Document registration, status tracking and retries.

A file moves pending -> chunked -> ready. Chunking saves the document's passages in one
transaction, so a crash never leaves half a document, and keyword search works straight
away. Embedding writes vectors in batches (so progress survives a restart) and marks the
document ready in the same transaction as its last vectors.
"""

import csv
import hashlib
import json
import logging
import re
from datetime import date
from fnmatch import fnmatch
from pathlib import Path

import psycopg

from agentic_ai.config import PROCESSED_DIR, RAW_DIR, ROOT, cached_config
from agentic_ai.database import documents, passages, runs
from agentic_ai.fileio import atomic_write_text
from agentic_ai.ingestion import segment
from agentic_ai.ingestion.embed import QuotaExhausted, RateLimited, RateLimiter, passage_title

log = logging.getLogger("agentic_ai.ingestion")

SEC_NAME = re.compile(r"^(?P<form>[^_]+)_(?P<filed>\d{4}-\d{2}-\d{2})_(?P<accession>[\d-]+)__(?P<name>.+)$")
TRANSCRIPT_NAME = re.compile(r"^(?P<period>\d{4}Q[1-4])\.json$")
OTHER_NAME = re.compile(r"^(?P<kind>[a-z_]+)__(?P<date>\d{4}-\d{2}-\d{2})__(?P<name>.+)$")
ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}"


class NeedsAttention(Exception):
    """The file can't be identified safely, so it is flagged instead of guessed."""


def file_hash(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def rel(path: Path) -> str:
    return path.resolve().relative_to(RAW_DIR.resolve()).as_posix()


def quarter_of(day: date) -> str:
    return f"{day.year}Q{(day.month - 1) // 3 + 1}"


def last_finished_quarter(day: date) -> str:
    q = (day.month - 1) // 3 + 1
    return f"{day.year - 1}Q4" if q == 1 else f"{day.year}Q{q - 1}"


def fiscal_period_for(form: str, report_date: date | None, filed: date) -> str:
    """10-K -> the fourth quarter of its year. 10-Q -> its quarter. An 8-K -> the last
    quarter that had finished by its filing date (8-Ks record the event date, not a
    quarter end)."""
    if form == "10-K":
        year = report_date.year if report_date else filed.year - 1
        return f"{year}Q4"
    if form == "10-Q" and report_date:
        return quarter_of(report_date)
    return last_finished_quarter(filed)


def is_watched(path: Path) -> bool:
    try:
        parts = Path(rel(path)).parts
    except ValueError:
        return False
    if len(parts) != 3:
        return False
    cfg = cached_config("ingestion")["watch"].get(parts[0])
    return bool(cfg) and any(fnmatch(parts[2].lower(), p) for p in cfg["patterns"])


def load_index() -> dict[str, dict]:
    """raw_path (relative to data/raw) -> the pipeline's index.csv row."""
    path = PROCESSED_DIR / "index.csv"
    if not path.exists():
        return {}
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    out = {}
    for row in rows:
        if row.get("raw_path"):
            out[Path(row["raw_path"]).relative_to("data/raw").as_posix()] = row
    return out


def not_available_rows() -> list[dict]:
    path = PROCESSED_DIR / "index.csv"
    if not path.exists():
        return []
    with open(path, newline="", encoding="utf-8") as f:
        return [r for r in csv.DictReader(f) if r["status"] == "not_available"]


def describe(path: Path, index: dict[str, dict]) -> dict:
    """The document fields that can be read from a file's path (and index.csv)."""
    raw_path = rel(path)
    kind, ticker, name = Path(raw_path).parts
    fields = {"raw_path": raw_path, "file_name": name, "ticker": ticker.upper()}
    if kind == "sec":
        m = SEC_NAME.match(name)
        if not m:
            raise NeedsAttention(f"SEC file name doesn't show its form and accession: {name}")
        filed = date.fromisoformat(m["filed"])
        stem = name.split("__", 1)[0]
        row = index.get(raw_path) or next(
            (r for p, r in index.items() if Path(p).name.split("__", 1)[0] == stem), None
        )
        report = date.fromisoformat(row["period"]) if row and row.get("period") else None
        url = None
        if row and row.get("source_url"):
            url = row["source_url"].rsplit("/", 1)[0] + "/" + m["name"]
        fields.update(doc_type=m["form"], accession=m["accession"], published_on=filed,
                      fiscal_period=fiscal_period_for(m["form"], report, filed),
                      source="sec_edgar", source_url=url)
    elif kind == "transcripts":
        m = TRANSCRIPT_NAME.match(name)
        if not m:
            raise NeedsAttention(f"Transcript file name isn't a quarter: {name}")
        fields.update(doc_type="earnings_call", fiscal_period=m["period"], source="alpha_vantage")
    elif kind == "other":
        m = OTHER_NAME.match(name)
        kinds = cached_config("ingestion")["document_kinds"]
        if not m or kinds.get(m["kind"]) != "generic":
            raise NeedsAttention(
                f"Other documents need a name like <kind>__<YYYY-MM-DD>__<name>, with a kind "
                f"listed in configs/ingestion.yaml: {name}"
            )
        day = date.fromisoformat(m["date"])
        meta = path.with_name(path.name + ".meta.json")
        url = json.loads(meta.read_text(encoding="utf-8")).get("source_url") if meta.exists() else None
        fields.update(doc_type=m["kind"], published_on=day, fiscal_period=quarter_of(day),
                      source="company", source_url=url)
    else:
        raise NeedsAttention(f"Unknown folder: {kind}")
    return fields


def register(conn: psycopg.Connection, path: Path, index: dict[str, dict] | None = None) -> int | None:
    """Record a file. Returns the new document id, or None if this exact content is already
    recorded. A changed file gets a new version; the old one stays so citations keep working."""
    raw_path = rel(path)
    content_hash = file_hash(path)
    if documents.find_version(conn, raw_path, content_hash):
        return None
    previous = documents.current_for_path(conn, raw_path)
    try:
        fields = describe(path, index if index is not None else load_index())
        known = {c["ticker"] for c in documents.list_companies(conn)}
        if fields["ticker"] not in known:
            raise NeedsAttention(f"Company {fields['ticker']} isn't in configs/pipeline.yaml")
        fields.update(content_hash=content_hash, status="pending")
    except NeedsAttention as e:
        fields = {"raw_path": raw_path, "file_name": path.name, "content_hash": content_hash,
                  "source": "unknown", "status": "needs_attention", "last_error": str(e)}
        log.warning("needs attention: %s (%s)", raw_path, e)
    with conn.transaction():
        if previous:
            documents.mark_not_current(conn, previous["id"])
        doc_id = documents.insert(conn, fields)
    return doc_id


# --- chunking --------------------------------------------------------------------------------


def _filing_files(doc: dict) -> tuple[str, list[dict]]:
    """The filing's text and its sections, built with filing_text if they are missing."""
    from agentic_ai.data_pipeline import filing_text

    stem = doc["file_name"].split("__", 1)[0]
    text_path = PROCESSED_DIR / "sec" / doc["ticker"] / f"{stem}.txt"
    sections_path = text_path.with_suffix(".sections.json")
    if not (text_path.exists() and sections_path.exists()):
        raw_dir = RAW_DIR / "sec" / doc["ticker"]
        files = sorted(raw_dir.glob(f"{stem}__*"))
        index = load_index()
        primary = next((f for f in files if rel(f) in index), files[0] if files else None)
        if primary is None:
            raise FileNotFoundError(f"No raw files for {stem}")
        ordered = [primary, *[f for f in files if f != primary]]
        docs = [(f.name.split("__", 1)[1], f.read_text(encoding="utf-8")) for f in ordered]
        text, sections = filing_text.parse_filing(docs, doc["doc_type"])
        # The text is written last, so a cached text file always has its sections file.
        atomic_write_text(sections_path, json.dumps(sections, indent=1))
        atomic_write_text(text_path, text)
    text = text_path.read_text(encoding="utf-8")
    sections = json.loads(sections_path.read_text(encoding="utf-8"))
    return text, sections


def build_passages(doc: dict, rule: segment.Rule) -> list[dict]:
    """Segment one document into passage rows ready for storage."""
    path = RAW_DIR / doc["raw_path"]
    kind = cached_config("ingestion")["document_kinds"].get(doc["doc_type"], "generic")
    if kind == "filing":
        text, sections = _filing_files(doc)
        name = doc["file_name"].split("__", 1)[1]
        rows = segment.segment_filing(text, sections, name, rule)
    elif kind == "transcript":
        data = json.loads(path.read_text(encoding="utf-8"))
        _, rows = segment.segment_transcript(data, rule)
    else:
        suffix = path.suffix.lower()
        pages = None
        if suffix == ".pdf":
            page_texts = segment.pdf_pages(path)
            text, pages, pos = "", [], 0
            for page_text in page_texts:
                chunk = page_text.strip() + "\n\n"
                pages.append((pos, pos + len(chunk)))
                text += chunk
                pos += len(chunk)
        elif suffix in (".htm", ".html"):
            text = segment.html_to_text(path.read_text(encoding="utf-8", errors="replace"))
        else:
            text = path.read_text(encoding="utf-8", errors="replace")
        rows = segment.segment_generic(text, rule, pages)
    out = []
    for position, row in enumerate(rows):
        out.append({
            **{k: None for k in ("speaker", "speaker_role", "call_part", "page")},
            **row,
            "id": passages.passage_id(doc["content_hash"], position, row["text"]),
            "document_id": doc["id"], "ticker": doc["ticker"], "doc_type": doc["doc_type"],
            "fiscal_period": doc["fiscal_period"], "published_on": doc["published_on"],
            "position": position, "text_hash": passages.text_hash(row["text"]),
        })
    return out


def chunk(conn: psycopg.Connection, doc: dict) -> int:
    cfg = cached_config("ingestion")
    rule = segment.Rule.from_config(cfg)
    rows = build_passages(doc, rule)
    with conn.transaction():
        passages.save_passages(conn, rows)
        total, embeddable, embedded = passages.count_for_document(conn, doc["id"])
        status = "ready" if embeddable == embedded else "chunked"
        documents.update(conn, doc["id"], status=status, passage_count=total,
                         embedded_count=embedded, attempts=0, last_error=None, next_retry_at=None,
                         segmenter_version=cfg["segmentation"]["version"])
    return total


# --- embedding -------------------------------------------------------------------------------


class Budget:
    """The daily embedding budget, counted in Postgres so every process shares it."""

    def __init__(self, cfg: dict):
        self.daily = cfg.get("daily_budget")  # None: no daily limit, as for a local model
        self.reserve = cfg.get("reserve_for_search") or 0

    def remaining(self, conn: psycopg.Connection) -> float:
        if self.daily is None:
            return float("inf")
        return self.daily - self.reserve - runs.usage_today(conn, "embed")


def embed(conn: psycopg.Connection, doc: dict, embedder, limiter: RateLimiter, budget: Budget) -> int:
    """Add vectors to a chunked document's passages, in batches. Returns how many were added.
    Raises QuotaExhausted when the daily budget runs out."""
    cfg = cached_config("ingestion")["embedding"]
    batch_size = cfg.get("batch_size", 40)
    added = 0
    while True:
        todo = passages.to_embed(conn, doc["id"], limit=batch_size)
        conn.commit()
        if not todo:
            break
        if budget.remaining(conn) < len(todo):
            raise QuotaExhausted("daily embedding budget used up")
        if not getattr(embedder, "is_local", False):
            limiter.acquire(len(todo))
        vectors = embedder.embed_documents([(passage_title(r), r["text"]) for r in todo])
        with conn.transaction():
            passages.save_vectors(conn, list(zip([r["id"] for r in todo], vectors)))
            runs.count_usage(conn, "embed", len(todo))
            total, embeddable, embedded = passages.count_for_document(conn, doc["id"])
            fields = {"embedded_count": embedded, "embedding_model": embedder.model}
            if embedded >= embeddable:
                fields.update(status="ready", attempts=0, last_error=None, next_retry_at=None)
            documents.update(conn, doc["id"], **fields)
        added += len(todo)
    total, embeddable, embedded = passages.count_for_document(conn, doc["id"])
    if embedded >= embeddable:
        documents.update(conn, doc["id"], status="ready", embedded_count=embedded)
        conn.commit()
    return added


def process(conn: psycopg.Connection, doc: dict, embedder=None, limiter=None, budget=None,
            stages: tuple[str, ...] = ("chunk", "embed")) -> str:
    """Move one document forward as far as the enabled stages allow. Returns its status.
    Temporary failures are retried with increasing delays; QuotaExhausted propagates, because
    hitting the daily limit is a pause and not a failure."""
    retry = cached_config("ingestion")["retries"]
    try:
        if doc["status"] == "pending" and "chunk" in stages:
            chunk(conn, doc)
            doc = documents.get(conn, doc["id"])
            conn.commit()
        if doc["status"] == "chunked" and "embed" in stages and embedder is not None:
            embed(conn, doc, embedder, limiter, budget)
            doc = documents.get(conn, doc["id"])
            conn.commit()
        return doc["status"]
    except (QuotaExhausted, RateLimited):
        conn.rollback()
        raise
    except NeedsAttention as e:
        conn.rollback()
        documents.update(conn, doc["id"], status="needs_attention", last_error=str(e))
        conn.commit()
        return "needs_attention"
    except Exception as e:  # noqa: BLE001 - one bad file must not stop the worker
        conn.rollback()
        log.exception("document %s failed", doc["id"])
        status = documents.record_failure(conn, doc["id"], f"{type(e).__name__}: {e}",
                                          retry["max_attempts"], retry["backoff_seconds"])
        conn.commit()
        return status


# --- catch-up scan ---------------------------------------------------------------------------


def watched_files() -> list[Path]:
    cfg = cached_config("ingestion")["watch"]
    out = []
    for kind, spec in cfg.items():
        base = RAW_DIR / kind
        if not base.exists():
            continue
        for ticker_dir in sorted(p for p in base.iterdir() if p.is_dir()):
            for f in sorted(ticker_dir.iterdir()):
                if f.is_file() and any(fnmatch(f.name.lower(), p) for p in spec["patterns"]):
                    out.append(f)
    return out


def catch_up(conn: psycopg.Connection, tickers: list[str] | None = None) -> dict:
    """Compare data/raw/ with the documents table: register new or changed files, flag deleted
    ones, record not-available transcripts and fill in fiscal periods from index.csv."""
    index = load_index()
    known = documents.known_files(conn)
    seen, added = set(), 0
    for path in watched_files():
        raw_path = rel(path)
        ticker = Path(raw_path).parts[1].upper()
        if tickers and ticker not in tickers:
            continue
        seen.add(raw_path)
        if register(conn, path, index):
            added += 1
        conn.commit()
    flagged = 0
    for raw_path, row in known.items():
        ticker = Path(raw_path).parts[1].upper()
        if (tickers and ticker not in tickers) or raw_path in seen:
            continue
        if not (RAW_DIR / raw_path).exists() and row["status"] != "needs_attention":
            documents.update(conn, row["id"], status="needs_attention",
                             last_error="The file was deleted from data/raw/; nothing was removed.")
            flagged += 1
    for row in not_available_rows():
        if not tickers or row["ticker"] in tickers:
            documents.upsert_not_available(conn, row["ticker"], "earnings_call", row["period"],
                                           "alpha_vantage")
    conn.commit()
    invalid = apply_invalid_documents(conn)
    return {"registered": added, "deleted_flagged": flagged, "marked_invalid": invalid}


def apply_invalid_documents(conn: psycopg.Connection) -> int:
    """Mark the documents listed under invalid_documents in configs/ingestion.yaml. An entry
    names the file's content hash, so a corrected file saved under the same path is not marked."""
    marked = 0
    for entry in cached_config("ingestion").get("invalid_documents") or []:
        row = documents.current_for_path(conn, entry["raw_path"])
        if row is None or row["status"] == "invalid" or row["content_hash"] != entry["content_hash"]:
            continue
        with conn.transaction():
            removed = documents.mark_invalid(conn, row["id"], entry["reason"])
        log.warning("marked invalid: %s (%s); %d passage(s) removed", entry["raw_path"], entry["reason"], removed)
        marked += 1
    return marked


def reset_other_model_vectors(conn: psycopg.Connection, model: str) -> dict:
    """Clear vectors made by any other embedding model, so the worker re-embeds them with the
    configured one. Vectors from different models can't be compared, so mixing them would
    make semantic search meaningless. Passages, citations and keyword search are untouched."""
    with conn.transaction():
        docs = conn.execute(
            "SELECT id FROM documents WHERE embedding_model IS NOT NULL AND embedding_model <> %s",
            (model,)).fetchall()
        ids = [d["id"] for d in docs]
        cleared = 0
        if ids:
            cleared = conn.execute(
                "UPDATE passages SET embedding = NULL WHERE document_id = ANY(%s) AND embedding IS NOT NULL",
                (ids,)).rowcount
            conn.execute(
                "UPDATE documents SET embedding_model = NULL, embedded_count = 0, updated_at = now(), "
                "status = CASE WHEN status = 'ready' THEN 'chunked' ELSE status END WHERE id = ANY(%s)",
                (ids,))
        initiatives = conn.execute(
            "UPDATE initiatives SET embedding = NULL, embedding_model = NULL "
            "WHERE embedding IS NOT NULL AND embedding_model IS DISTINCT FROM %s", (model,)).rowcount
    if ids or initiatives:
        log.info("embedding model is now %s: cleared %d passage vectors in %d documents and %d "
                 "initiative vectors made by another model", model, cleared, len(ids), initiatives)
    return {"documents": len(ids), "passages": cleared, "initiatives": initiatives}


def sync_companies(conn: psycopg.Connection) -> None:
    from agentic_ai.config import company_details

    ciks = {}
    tickers_file = RAW_DIR / "sec" / "company_tickers.json"
    if tickers_file.exists():
        data = json.loads(tickers_file.read_text(encoding="utf-8"))
        ciks = {v["ticker"].upper(): int(v["cik_str"]) for v in data.values()}
    documents.sync_companies(conn, company_details(), ciks)
    conn.commit()


def root_relative(path: Path) -> str:
    return path.resolve().relative_to(ROOT).as_posix()
