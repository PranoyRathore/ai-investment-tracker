"""Clean text and section labels for SEC filings, parsed by EdgarTools.

A filing becomes one text and a list of sections, where each section is a character range
of that text. The ranges cover each document in the filing exactly once, so no text is lost
or repeated, and a passage cut from the text can always be traced to one section.
EdgarTools finds where sections start; its labels are checked here because it can put an
item in the wrong Part, repeat a section under a false label, or miss a section.
"""

import re

K_PARTS = {
    "I": {"1", "1A", "1B", "1C", "2", "3", "4"},
    "II": {"5", "6", "7", "7A", "8", "9", "9A", "9B", "9C"},
    "III": {"10", "11", "12", "13", "14"},
    "IV": {"15", "16"},
}
Q_PARTS = {"I": {"1", "2", "3", "4"}, "II": {"1", "1A", "2", "3", "4", "5", "6"}}
PART_ORDER = {"I": 1, "II": 2, "III": 3, "IV": 4}
# Item numbers repeat between a 10-Q's Parts, so its headings say which Part an item is in.
Q_PART_I_TITLE = re.compile(r"(?i)financial\s+statements|management.s\s+discussion|quantitative|controls")
Q_PART_II_TITLE = re.compile(
    r"(?i)legal\s+proceedings|risk\s+factors|unregistered|defaults|mine\s+safety|other\s+information|exhibits"
)
HEADING_WINDOW = 300  # headers such as "Table of Contents" can come before an item's heading
TRUSTED_CONFIDENCE = 0.95  # enough to keep a section whose heading can't be seen in its text
MIN_TRUSTED_CHARS = 500
MAX_SIGNATURE_GAP = 3000  # characters between "/s/" marks in one signature block
MAX_UNMARKED_SIGNATURES = 5000  # a block's length when its signatures have no "/s/" marks
SIGNATURE_LINE_CHARS = 200  # a signer's name and title, after the last "/s/" mark
MIN_TEXT_AFTER_SIGNATURES = 1000  # less than this after the block is left where it is
LAST_SECTIONS = {"signatures", "part_iv_item_16"}  # both are short, and other text can follow them
NOT_SIGNATURES = re.compile(  # headings of what follows a signature page
    r"(?im)^\s*(schedule\s+[ivx]+\b|report\s+of\s+independent|index\s+to\s+(consolidated\s+)?financial"
    r"|financial\s+statement\s+schedules|condensed\s+financial\s+information)"
)


def _restore_cut_cells(text: str, tables: list) -> str:
    """EdgarTools' text output cuts table cells over about 500 characters and adds "...",
    and some filings lay out whole paragraphs as tables. Put the full cell text back."""
    for table in tables:
        for row in [*(table.headers or []), *(table.rows or [])]:
            # Header rows arrive as plain lists of cells, body rows as objects holding them.
            for cell in row if isinstance(row, list) else row.cells:
                for paragraph in cell.text().split("\n"):  # each one is rendered and cut separately
                    full = " ".join(paragraph.split())
                    if len(full) < 400:
                        continue
                    start = text.find(full[:200])
                    end = text.find("...", start)
                    line_end = text.find("\n", start)
                    cut_here = start >= 0 and end >= 0 and (line_end < 0 or end < line_end)
                    if cut_here and full.startswith(text[start:end]):
                        text = text[:start] + full + text[end + 3 :]
    return text


def _item_label(item: str | None, form: str | None) -> str | None:
    """The item as filings write it: EdgarTools reports 8-K Item 2.02 as "202"."""
    if form == "8-K" and item and re.fullmatch(r"\d{3}", item):
        return f"{item[0]}.{item[1:]}"
    return item


def _heading_match(label: str | None, section_text: str) -> re.Match | None:
    window = section_text[:HEADING_WINDOW]
    if label is None:
        return re.search(r"(?i)\bsignatures?\b", window)
    return re.search(rf"(?i)\bitem\W*{re.escape(label)}\b", window)


def _part_of(form: str | None, label: str, heading_line: str, reported: str | None) -> str | None:
    """The Part an item belongs to, or "" if this form has no such item."""
    if form == "10-K":
        return next((part for part, items in K_PARTS.items() if label in items), "")
    if form == "10-Q":
        if Q_PART_II_TITLE.search(heading_line):
            part = "II"
        elif Q_PART_I_TITLE.search(heading_line):
            part = "I"
        else:
            part = str(reported or "").upper().replace("PART ", "")
        return part if label in Q_PARTS.get(part, ()) else ""
    return None


def _section_name(part: str | None, label: str | None) -> str:
    if label is None:
        return "signatures"
    name = f"item_{label}".lower().replace(".", "_")
    return f"part_{part.lower()}_{name}" if part else name


def _locate(section_text: str, offset: int, text: str) -> int:
    """Where a section starts in the document text, or -1. Matching the words that follow the
    start, and taking the last match, avoids the same words in the table of contents. Only
    letters and digits are compared, because a section's text and the document's text can
    differ in dashes, apostrophes and table layout."""
    words = re.findall(r"\w+", section_text[offset : offset + 2000])
    for count in (25, 12, 5):
        pattern = r"\W*".join(re.escape(word) for word in words[:count])
        matches = list(re.finditer(rf"(?<!\w){pattern}", text)) if pattern else []
        if matches:
            return matches[-1].start()
    return -1


def _found_sections(sections: dict, form: str | None, text: str) -> list[dict]:
    """EdgarTools' sections with bad labels corrected or dropped, one per name and start."""
    candidates = []
    for section in sections.values():
        section_text = section.text() or ""
        label = _item_label(section.item, form)
        heading = _heading_match(label, section_text)
        trusted = section.confidence >= TRUSTED_CONFIDENCE and len(section_text) >= MIN_TRUSTED_CHARS
        if heading is None and (label is None or not trusted):
            continue
        offset = heading.start() if heading else 0
        heading_line = section_text[offset:].lstrip().split("\n", 1)[0].strip()
        part = None
        if label is not None:
            part = _part_of(form, label, heading_line, section.part)
            if part == "":
                continue
        start = _locate(section_text, offset, text)
        if start < 0:
            continue
        candidates.append(
            {
                "section": _section_name(part, label),
                "part": part,
                "item": label,
                "heading": " ".join(heading_line.split())[:200],
                "confidence": section.confidence,
                "start": start,
            }
        )
    # Best first, so a repeated name or start keeps its most reliable version.
    candidates.sort(key=lambda c: (-c["confidence"], c["start"]))
    kept, names, starts = [], set(), set()
    for candidate in candidates:
        if candidate["section"] not in names and candidate["start"] not in starts:
            names.add(candidate["section"])
            starts.add(candidate["start"])
            kept.append(candidate)
    return _in_item_order(sorted(kept, key=lambda c: c["start"]))


def _item_rank(section: dict) -> tuple | None:
    """Sort key for where an item belongs in its form, or None if it has no fixed place."""
    number = re.fullmatch(r"(\d+)([A-Z]?)", section["item"] or "")
    if not number or not section["part"]:
        return None
    return (PART_ORDER[section["part"]], int(number[1]), number[2])


def _in_item_order(sections: list[dict]) -> list[dict]:
    """Items run forward through a 10-K or 10-Q, so a section out of place was mislocated or
    mislabeled. Keep the longest run in the right order and drop the rest."""
    ranked = [section for section in sections if _item_rank(section)]
    best: list[list[dict]] = []  # best[i]: the longest ordered run ending at ranked[i]
    for i, section in enumerate(ranked):
        earlier = [best[j] for j in range(i) if _item_rank(ranked[j]) < _item_rank(section)]
        best.append([*max(earlier, key=len, default=[]), section])
    keep = {id(section) for section in max(best, key=len, default=[])}
    return [s for s in sections if not _item_rank(s) or id(s) in keep]


def _unlabeled(start: int) -> dict:
    return {"section": "unlabeled", "part": None, "item": None, "heading": None, "confidence": None, "start": start}


def _signature_block_end(text: str, start: int, end: int) -> int:
    """Where a signature block stops. It is the last run of "/s/" marks, because a later one
    far away belongs to something else, such as an auditor's report in the financial statements."""
    following = NOT_SIGNATURES.search(text, start, end)
    limit = following.start() if following else end
    last = None
    for mark in re.finditer(r"(?i)/s/", text[start:limit]):
        if mark.start() - (last or 0) > MAX_SIGNATURE_GAP:
            break
        last = mark.start()
    if last is None:
        cap = min(limit, start + MAX_UNMARKED_SIGNATURES)
        line_end = text.rfind("\n", start, cap)
        return cap if cap == limit or line_end < 0 else line_end
    blank_line = text.find("\n\n", start + last + SIGNATURE_LINE_CHARS, limit)
    return blank_line if blank_line >= 0 else limit


def _end_signatures_at_block(sections: list[dict], text: str) -> list[dict]:
    """A section runs until the next one starts, so whatever follows a filing's last section,
    such as financial statements, would be given its label. Mark that text unlabeled."""
    result = []
    for section in sections:
        result.append(section)
        if section["section"] not in LAST_SECTIONS:
            continue
        block_end = _signature_block_end(text, section["start"], section["end"])
        if section["end"] - block_end >= MIN_TEXT_AFTER_SIGNATURES:
            result.append({**_unlabeled(block_end), "end": section["end"]})
            section["end"] = block_end
    return result


def parse_document(html: str, form: str | None = None) -> tuple[str, list[dict]]:
    """Text of one document and its sections, as ranges that cover all of the text. A range
    with no identifiable section, such as a cover page, is labeled "unlabeled"."""
    # Imported here because EdgarTools is slow to load and transcript runs don't need it.
    from edgar.documents import ParserConfig, parse_html

    doc = parse_html(html, ParserConfig(form=form))
    text = _restore_cut_cells(doc.text(), doc.tables)
    text = text.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not text:
        return "", []
    found = _found_sections(doc.sections, form, text)
    if not found or found[0]["start"] > 0:
        found.insert(0, _unlabeled(0))
    for section, following in zip(found, [*found[1:], None]):
        section["end"] = following["start"] if following else len(text)
    return text, _end_signatures_at_block(found, text)


def parse_filing(documents: list[tuple[str, str]], form: str | None) -> tuple[str, list[dict]]:
    """Text and sections of a filing from its (file name, html) documents, primary one first.
    Exhibits have no Items, so each is one section named after its file. Section ranges
    are positions in the returned text."""
    texts: list[str] = []
    sections: list[dict] = []
    position = 0
    for index, (name, html) in enumerate(documents):
        text, found = parse_document(html, form)
        if not text:
            continue
        if index > 0:
            found = [{**_unlabeled(0), "section": "exhibit", "heading": name, "end": len(text)}]
        for section in found:
            sections.append(
                {
                    **section,
                    "document": name,
                    "start": section["start"] + position,
                    "end": section["end"] + position,
                }
            )
        texts.append(text)
        position += len(text) + 2  # the blank line that joins documents below
    return "\n\n".join(texts), sections
