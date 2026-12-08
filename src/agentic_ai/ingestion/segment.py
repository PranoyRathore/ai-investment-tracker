"""Turn documents into passages.

Filings are read from their text and section files, and a passage never crosses a section
boundary. Transcripts keep the speaker, title, standard role and call part. Other company
documents are split into paragraphs under their headings.

Chunking rule: paragraphs are the unit, short neighbours in the same section or speaker
turn are merged, long ones are split at sentence boundaries, and table rows are marked so
they stay keyword-searchable but out of the embeddings. Every passage's text is an exact
slice of the document text, at `char_start:char_end`.
"""

import re
from dataclasses import dataclass

TABLE_LINE = re.compile(r"^(\s{2,}\S.*\s{3,}\S|.*[─━]{3,})")
SENTENCE_END = re.compile(r"(?<=[.!?])[\"')\]]?\s+(?=[A-Z0-9“\"(])")

SECTION_TITLES = {
    "part_i_item_1": "Business", "part_i_item_1a": "Risk Factors",
    "part_i_item_1b": "Unresolved Staff Comments", "part_i_item_1c": "Cybersecurity",
    "part_i_item_2": "Properties", "part_i_item_3": "Legal Proceedings",
    "part_ii_item_5": "Market for Common Equity", "part_ii_item_7": "MD&A",
    "part_ii_item_7a": "Market Risk", "part_ii_item_8": "Financial Statements",
    "part_ii_item_9a": "Controls and Procedures", "part_iii_item_10": "Directors and Officers",
    "part_iv_item_15": "Exhibits", "item_2_02": "Results of Operations",
    "unlabeled": "", "signatures": "Signatures",
}  # fmt: skip
Q_SECTION_TITLES = {
    "part_i_item_1": "Financial Statements", "part_i_item_2": "MD&A",
    "part_i_item_3": "Market Risk", "part_i_item_4": "Controls and Procedures",
    "part_ii_item_1": "Legal Proceedings", "part_ii_item_1a": "Risk Factors",
}  # fmt: skip


@dataclass
class Rule:
    min_chars: int = 200
    target_chars: int = 1600
    max_chars: int = 2400

    @classmethod
    def from_config(cls, cfg: dict) -> "Rule":
        seg = cfg.get("segmentation", {})
        return cls(seg.get("min_chars", 200), seg.get("target_chars", 1600), seg.get("max_chars", 2400))


def section_title(section: str | None, doc_type: str | None) -> str:
    if not section:
        return ""
    if doc_type == "10-Q" and section in Q_SECTION_TITLES:
        return Q_SECTION_TITLES[section]
    if section in SECTION_TITLES:
        return SECTION_TITLES[section]
    return section.replace("_", " ").strip()


# --- paragraphs and the chunking rule ---------------------------------------------------


def _blocks(text: str, start: int, end: int) -> list[tuple[int, int]]:
    """Paragraphs between start and end, as (start, end) offsets, separated by blank lines."""
    out = []
    pos = start
    for m in re.finditer(r"\n\s*\n", text[start:end]):
        b_end = start + m.start()
        if text[pos:b_end].strip():
            out.append(_trim(text, pos, b_end))
        pos = start + m.end()
    if text[pos:end].strip():
        out.append(_trim(text, pos, end))
    return out


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def is_table(block: str) -> bool:
    lines = [ln for ln in block.split("\n") if ln.strip()]
    if not lines:
        return False
    table_lines = sum(bool(TABLE_LINE.match(ln)) for ln in lines)
    return table_lines / len(lines) >= 0.5


def _split_long(text: str, start: int, end: int, rule: Rule) -> list[tuple[int, int]]:
    """Split a long paragraph at sentence boundaries into pieces near the target size."""
    if end - start <= rule.max_chars:
        return [(start, end)]
    cuts = [start + m.end() for m in SENTENCE_END.finditer(text[start:end])]
    pieces, piece_start = [], start
    for cut in cuts:
        if cut - piece_start >= rule.target_chars:
            pieces.append(_trim(text, piece_start, cut))
            piece_start = cut
    pieces.append(_trim(text, piece_start, end))
    # A piece with no sentence break inside can still be too long: cut it at a space.
    out = []
    for s, e in pieces:
        while e - s > rule.max_chars:
            cut = text.rfind(" ", s, s + rule.target_chars)
            cut = cut if cut > s else s + rule.target_chars
            out.append(_trim(text, s, cut))
            s = cut
        if text[s:e].strip():
            out.append(_trim(text, s, e))
    return out


def chunk_range(text: str, start: int, end: int, rule: Rule) -> list[tuple[int, int, bool]]:
    """Passages for one section or speaker turn, as (start, end, is_table)."""
    chunks: list[tuple[int, int, bool]] = []
    pending: tuple[int, int] | None = None  # short prose waiting to be merged forward
    for b_start, b_end in _blocks(text, start, end):
        if is_table(text[b_start:b_end]):
            if pending:  # a heading or caption above a table stays with the table
                b_start = pending[0]
                pending = None
            chunks.append((b_start, b_end, True))
            continue
        if pending:
            if b_end - pending[0] <= rule.target_chars:
                b_start = pending[0]
            else:
                chunks.append((*pending, False))
            pending = None
        if b_end - b_start < rule.min_chars:
            pending = (b_start, b_end)
            continue
        chunks.extend((s, e, False) for s, e in _split_long(text, b_start, b_end, rule))
    if pending:
        # Attach a short tail to the previous prose passage when it fits.
        if chunks and not chunks[-1][2] and pending[1] - chunks[-1][0] <= rule.max_chars:
            chunks[-1] = (chunks[-1][0], pending[1], False)
        else:
            chunks.append((*pending, False))
    return chunks


# --- filings -------------------------------------------------------------------------------


def segment_filing(text: str, sections: list[dict], file_name: str | None, rule: Rule) -> list[dict]:
    """Passages for one file of a filing. `sections` come from the filing's .sections.json;
    only those belonging to `file_name` are used, so an exhibit becomes its own document."""
    out = []
    for sec in sections:
        if file_name and sec.get("document") and sec["document"] != file_name:
            continue
        label = sec.get("section") or "unlabeled"
        for s, e, table in chunk_range(text, sec["start"], sec["end"], rule):
            out.append({"section": label, "char_start": s, "char_end": e, "is_table": table,
                        "text": text[s:e]})
    return out


# --- transcripts ---------------------------------------------------------------------------


def speaker_role(title: str | None, speaker: str | None = None) -> str:
    t = f"{title or ''} {speaker or ''}".lower()
    if "operator" in t:
        return "operator"
    if "analyst" in t:
        return "analyst"
    if "investor relations" in t or re.search(r"\bir\b", t):
        return "investor_relations"
    if re.search(r"\bceo\b|chief executive", t):
        return "ceo"
    if re.search(r"\bcfo\b|chief financial", t):
        return "cfo"
    return "executive"


def transcript_text(data: dict) -> tuple[str, list[dict]]:
    """The transcript's text, built exactly as the pipeline's processed .txt, and each turn's
    speaker, title and content offsets in it."""
    header = f"{data.get('symbol', '')} {data.get('quarter', '')} earnings call transcript".strip()
    parts, turns = [header], []
    pos = len(header)
    for part in data.get("transcript") or []:
        speaker = part.get("speaker") or "Unknown"
        label = speaker + (f" ({part['title']})" if part.get("title") else "")
        content = (part.get("content") or "").strip()
        block = f"{label}: {content}"
        pos += 2  # the blank line between blocks
        start = pos + len(label) + 2
        turns.append({"speaker": speaker, "title": part.get("title"), "start": start,
                      "end": start + len(content)})
        parts.append(block)
        pos += len(block)
    return "\n\n".join(parts), turns


def segment_transcript(data: dict, rule: Rule) -> tuple[str, list[dict]]:
    """Passages for an earnings call. Operator turns are left out, because they contain no
    company statements. Prepared remarks run until the first analyst speaks."""
    text, turns = transcript_text(data)
    out, call_part = [], "prepared_remarks"
    for turn in turns:
        role = speaker_role(turn["title"], turn["speaker"])
        if role == "analyst":
            call_part = "qa"
        if role == "operator":
            continue
        speaker = turn["speaker"] + (f" ({turn['title']})" if turn["title"] else "")
        for s, e, _table in chunk_range(text, turn["start"], turn["end"], rule):
            out.append({"speaker": speaker, "speaker_role": role, "call_part": call_part,
                        "section": call_part, "char_start": s, "char_end": e,
                        "is_table": False, "text": text[s:e]})
    return text, out


# --- other company documents ---------------------------------------------------------------

HEADING = re.compile(r"^[^\n.!?]{3,90}$")


def html_to_text(html: str) -> str:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript", "nav", "footer", "header"]):
        tag.decompose()
    for br in soup.find_all("br"):
        br.replace_with("\n")
    blocks = []
    for el in soup.find_all(["h1", "h2", "h3", "h4", "h5", "h6", "p", "li", "td", "blockquote"]):
        if el.find(["p", "li", "td"]):  # its children are listed separately
            continue
        line = " ".join(el.get_text(" ").split())
        if line:
            blocks.append(line)
    if not blocks:
        blocks = [" ".join(p.split()) for p in soup.get_text("\n").split("\n") if p.strip()]
    return "\n\n".join(blocks)


def pdf_pages(path) -> list[str]:
    """Text per page. Docling is the first candidate; pypdf is the fallback."""
    try:
        from pypdf import PdfReader
    except ImportError as e:
        raise RuntimeError("No PDF text extractor is installed (pip install pypdf)") from e
    return [page.extract_text() or "" for page in PdfReader(str(path)).pages]


def segment_generic(text: str, rule: Rule, pages: list[tuple[int, int]] | None = None) -> list[dict]:
    """Paragraphs under their headings. `pages` gives each page's (start, end) offsets."""
    out, heading = [], "body"
    for b_start, b_end in _blocks(text, 0, len(text)):
        block = text[b_start:b_end]
        if HEADING.match(block.strip()) and len(block) < 90 and not block.strip().endswith(":"):
            heading = block.strip()[:80]
        for s, e, table in chunk_range(text, b_start, b_end, rule):
            page = None
            if pages:
                page = next((i + 1 for i, (ps, pe) in enumerate(pages) if ps <= s < pe), None)
            out.append({"section": heading, "char_start": s, "char_end": e, "is_table": table,
                        "page": page, "text": text[s:e]})
    rows = _merge_short(out, rule)
    for row in rows:
        row["text"] = text[row["char_start"]:row["char_end"]]
        row.pop("merge", None)
    return rows


def _merge_short(rows: list[dict], rule: Rule) -> list[dict]:
    """Headings become their own tiny passages above; fold them into the next passage of the
    same section so they add context instead of noise."""
    out: list[dict] = []
    for row in rows:
        prev = out[-1] if out else None
        if (prev and not prev["is_table"] and not row["is_table"]
                and prev["char_end"] - prev["char_start"] < rule.min_chars
                and row["char_end"] - prev["char_start"] <= rule.target_chars
                and prev.get("page") == row.get("page")):
            prev["char_end"] = row["char_end"]
            prev["section"] = row["section"]
            prev["merge"] = True
            continue
        out.append(dict(row))
    return out
