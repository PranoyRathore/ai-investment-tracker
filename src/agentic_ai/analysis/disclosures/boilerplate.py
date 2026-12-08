"""Filing boilerplate found by code rules, not by the LLM.

Some text is boilerplate wherever it appears: risk factors, the controls-and-procedures
section, forward-looking-statement disclaimers and their bullet lists, and the "About the
company" block at the end of press releases. The LLM labels this text inconsistently (the same
paragraph can be boilerplate in one filing and strategy in the next), so these rules decide it
instead. The rules are in configs/extraction.yaml under `boilerplate`.
"""

import re

import psycopg

from agentic_ai.config import cached_config
from agentic_ai.database import passages
from agentic_ai.ingestion.segment import section_title

BULLET = re.compile(r"^\s*[•●▪◦\-–]\s+")
PAGE_LINE = re.compile(r"^\s*page \d+ of \d+\s*$", re.IGNORECASE)
ABOUT_LINE = re.compile(r"^About [A-Z][\w&.,'’ -]{1,60}$")


def rules() -> dict:
    return cached_config("extraction").get("boilerplate", {})


def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in text.split("\n") if ln.strip() and not PAGE_LINE.match(ln)]


def is_bullet_list(text: str, share: float = 0.5) -> bool:
    lines = _lines(text)
    return bool(lines) and sum(bool(BULLET.match(ln)) for ln in lines) / len(lines) >= share


def _mentions_forward_looking(text: str, phrases: list[str]) -> bool:
    low = text.lower()
    return any(p in low for p in phrases)


def classify(conn: psycopg.Connection, row: dict, cfg: dict | None = None) -> str | None:
    """Why the passage is boilerplate, or None. `row` is a passage with document_id, position,
    doc_type, section and text."""
    cfg = rules() if cfg is None else cfg
    if not cfg:
        return None
    doc_type, section, text = row.get("doc_type"), row.get("section"), row["text"]
    if section and section in (cfg.get("sections") or {}).get(doc_type, []):
        return f"section: {section_title(section, doc_type)}"
    phrases = [p.lower() for p in cfg.get("forward_looking_phrases", [])]
    if phrases and _mentions_forward_looking(text, phrases):
        return "forward-looking statements"
    share = cfg.get("bullet_share", 0.5)
    if phrases and is_bullet_list(text, share):
        # A bullet list continues a disclaimer when the paragraph that introduces the list
        # (the nearest earlier passage that isn't itself a list) talks about forward-looking statements.
        back = cfg.get("look_back", 6)
        earlier = passages.neighbours(conn, row["document_id"], row["position"], back)
        for nb in reversed([n for n in earlier if n["position"] < row["position"]]):
            if nb["section"] != section:
                break
            if is_bullet_list(nb["text"], share):
                continue
            if _mentions_forward_looking(nb["text"], phrases):
                return "forward-looking statements list"
            break
    if cfg.get("about_blocks"):
        lines = _lines(text)
        if lines and ABOUT_LINE.match(lines[0]):
            return "press release 'About' section"
    return None


def apply(conn: psycopg.Connection, ticker: str) -> int:
    """Mark current, unreviewed disclosures whose passage is boilerplate by rule."""
    cfg = rules()
    if not cfg:
        return 0
    rows = conn.execute(
        "SELECT d.id, p.document_id, p.position, p.doc_type, p.section, p.text "
        "FROM disclosures d JOIN passages p ON p.id = d.passage_id "
        "WHERE d.ticker = %s AND d.superseded_by_run_id IS NULL AND d.review_status = 'unreviewed' "
        "AND d.disclosure_type <> 'risk_boilerplate'",
        (ticker,),
    ).fetchall()
    marked = 0
    for r in rows:
        reason = classify(conn, r, cfg)
        if reason:
            conn.execute("UPDATE disclosures SET disclosure_type = 'risk_boilerplate', boilerplate_rule = %s "
                         "WHERE id = %s", (reason, r["id"]))
            marked += 1
    return marked
