import csv
import json
from datetime import date

import pytest

from agentic_ai.data_pipeline import edgar, filing_text, http, run, transcripts


class FakeResponse:
    def __init__(self, data=None, text=""):
        self._data = data
        self.text = text

    def json(self):
        return self._data


def _columns(rows):
    """Build EDGAR's column-oriented filing arrays from a list of dicts."""
    return {key: [row[key] for row in rows] for key in rows[0]}


def _filing(acc, form, filed, items=""):
    return {
        "accessionNumber": acc,
        "form": form,
        "filingDate": filed,
        "reportDate": filed,
        "items": items,
        "primaryDocument": f"{acc}.htm",
    }


@pytest.fixture
def sec_env(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "Test User test@example.com")


@pytest.fixture
def pipeline_dirs(monkeypatch, tmp_path):
    monkeypatch.setattr(run, "ROOT", tmp_path)
    monkeypatch.setattr(run, "RAW_DIR", tmp_path / "data" / "raw")
    monkeypatch.setattr(run, "PROCESSED_DIR", tmp_path / "data" / "processed")
    return tmp_path


def test_list_filings_filters_and_pages(monkeypatch, sec_env):
    recent = [
        _filing("a-4", "8-K", "2024-08-01", "5.07"),  # not earnings
        _filing("a-3", "8-K", "2024-05-02", "2.02,9.01"),
        _filing("a-2", "10-K", "2023-11-03"),
        _filing("a-x", "4", "2023-10-01"),  # form not wanted
    ]
    older = [_filing("a-1", "10-Q", "2021-05-01"), _filing("a-0", "10-Q", "2020-05-01")]
    pages = {
        "CIK0000000042.json": {
            "filings": {
                "recent": _columns(recent),
                "files": [
                    {"name": "page-1.json", "filingTo": "2021-06-30"},
                    {"name": "page-2.json", "filingTo": "2019-12-31"},  # too old, not fetched
                ],
            }
        },
        "page-1.json": _columns(older),
    }
    requested = []

    def fake_get(url, params=None, headers=None):
        name = url.rsplit("/", 1)[-1]
        requested.append(name)
        assert headers["User-Agent"].endswith("test@example.com")
        return FakeResponse(pages[name])

    monkeypatch.setattr(http, "get", fake_get)
    out = edgar.list_filings(42, ["10-K", "10-Q", "8-K"], date(2021, 1, 1), ["2.02"])
    assert [f["accessionNumber"] for f in out] == ["a-1", "a-2", "a-3"]
    assert "page-2.json" not in requested


def test_sec_requires_user_agent(monkeypatch):
    monkeypatch.delenv("SEC_USER_AGENT", raising=False)
    with pytest.raises(RuntimeError, match="SEC_USER_AGENT"):
        edgar.list_filings(1, ["10-K"], date(2021, 1, 1))


def test_exhibit_names_from_index_page():
    html = """<table class="tableFile">
      <tr><th>Seq</th><th>Description</th><th>Document</th><th>Type</th></tr>
      <tr><td>1</td><td>8-K</td><td><a href="/ix?doc=/Archives/x/a8k.htm">a8k.htm</a></td><td>8-K</td></tr>
      <tr><td>2</td><td>Release</td><td><a href="/Archives/x/ex991.htm">ex991.htm</a></td><td>EX-99.1</td></tr>
    </table>"""
    assert edgar._exhibit_names(html, "EX-99") == ["ex991.htm"]


def test_exhibit_rule_is_by_form_and_not_by_company(monkeypatch, sec_env):
    index_page = """<table class="tableFile">
      <tr><td>1</td><td>Report</td><td><a href="/x/ten_k.htm">ten_k.htm</a></td><td>10-K</td></tr>
      <tr><td>2</td><td>Annual report</td><td><a href="/x/ar.htm">ar.htm</a></td><td>EX-13</td></tr>
      <tr><td>3</td><td>Other</td><td><a href="/x/sub.htm">sub.htm</a></td><td>EX-21</td></tr>
    </table>"""
    monkeypatch.setattr(edgar, "download_document", lambda cik, acc, name: index_page)
    rule = {"10-K": ["EX-13"], "8-K": ["EX-99"]}
    assert edgar.list_exhibits(1, "10-K", "a-1", rule) == ["ar.htm"]
    assert edgar.list_exhibits(2, "8-K", "a-2", rule) == []  # a filing without one is fine
    assert edgar.list_exhibits(3, "10-Q", "a-3", rule) == []  # no rule, so no request is needed


def test_collect_missing_exhibits_adds_only_what_is_missing(monkeypatch, pipeline_dirs):
    raw = pipeline_dirs / "data/raw/sec/AAPL"
    raw.mkdir(parents=True)
    (raw / "10-K_2024_a__main.htm").write_text("main", encoding="utf-8")
    (raw / "10-K_2024_b__main.htm").write_text("main", encoding="utf-8")
    (raw / "10-K_2024_b__ar.htm").write_text("have it", encoding="utf-8")

    def row(key):
        return {
            "ticker": "AAPL", "cik": "42", "doc_type": "filing", "form": "10-K", "accession": key,
            "status": "ok", "raw_path": f"data/raw/sec/AAPL/10-K_2024_{key}__main.htm",
            "text_path": f"data/processed/sec/AAPL/10-K_2024_{key}.txt",
        }  # fmt: skip

    monkeypatch.setattr(run.edgar, "list_exhibits", lambda cik, form, acc, rule: ["ar.htm"])
    monkeypatch.setattr(run.edgar, "download_document", lambda cik, acc, name: f"new {name}")
    monkeypatch.setattr(run.filing_text, "parse_filing", lambda docs, form: ("|".join(h for _, h in docs), []))

    index = {"a": row("a"), "b": row("b")}
    assert run.collect_missing_exhibits(["AAPL"], {"exhibits": {}}, index) == 1
    assert (raw / "10-K_2024_a__ar.htm").read_text(encoding="utf-8") == "new ar.htm"
    assert (raw / "10-K_2024_b__ar.htm").read_text(encoding="utf-8") == "have it"
    text = pipeline_dirs / "data/processed/sec/AAPL/10-K_2024_a.txt"
    assert text.read_text(encoding="utf-8") == "main|new ar.htm"
    assert run.collect_missing_exhibits(["AAPL"], {"exhibits": {}}, index) == 0  # safe to re-run


def test_parse_document_strips_hidden_and_keeps_content():
    html = (
        "<html><head><title>t</title></head><body>"
        "<div style='display: none'><ix:header>dei:secret</ix:header></div>"
        "<script>x()</script><p>Revenue grew by <span>10%</span> this year.</p>"
        "<table><tr><td>Q1</td><td>$5</td></tr></table></body></html>"
    )
    text, _ = filing_text.parse_document(html, "10-K")
    assert "secret" not in text and "x()" not in text
    assert "Revenue grew by 10% this year." in text
    assert "Q1" in text and "$5" in text


def test_parse_document_keeps_long_table_cells_whole():
    words = " ".join(f"word{i}" for i in range(300))
    html = (
        f"<html><body><table><tr><td>Label</td><td>{words} ending.</td></tr></table>"
        "<p>Next paragraph follows the table here.</p></body></html>"
    )
    text, _ = filing_text.parse_document(html, "10-K")
    assert f"{words} ending." in " ".join(text.split())
    assert "..." not in text


class FakeSection:
    def __init__(self, item, part, body, confidence=0.95):
        self.item, self.part, self.body, self.confidence = item, part, body, confidence

    def text(self):
        return self.body


def _names(sections):
    return [s["section"] for s in sections]


def test_sections_correct_a_10q_item_in_the_wrong_part():
    legal = "Item\xa01. Legal Proceedings\n\nFor a description of any material pending legal matters see the notes."
    text = "Cover page.\n\nItem 1. Legal Proceedings\n\nFor a description of any material pending legal matters see the notes."
    found = filing_text._found_sections({"a": FakeSection("1", "I", legal, 0.5)}, "10-Q", text)
    assert _names(found) == ["part_ii_item_1"]
    assert found[0]["start"] == text.index("Item 1.")


def test_sections_drop_false_labels_and_repeats():
    body = "Item 1. | Financial Statements\n\nConsolidated balance sheets of the company follow in this report."
    note = "5. Segment Information\n\nIn conjunction with the transition of our new chief executive officer."
    text = f"{body}\n\n{note}"
    sections = {
        "real": FakeSection("1", "I", body),
        "false_item": FakeSection("1F", "I", body),  # not an item a 10-Q can have
        "note": FakeSection("5", "I", note, 0.5),  # a note to the accounts, not Item 5
    }
    assert _names(filing_text._found_sections(sections, "10-Q", text)) == ["part_i_item_1"]


def test_sections_match_the_heading_in_the_body_and_not_the_table_of_contents():
    body = "Item 7. Management's Discussion\n\nThe following is a discussion of our results for the year."
    text = f"Contents\nItem 7. Management's Discussion 12\n\n{body}"
    found = filing_text._found_sections({"a": FakeSection("7", "II", body)}, "10-K", text)
    assert found[0]["start"] == text.index(body)
    assert found[0]["part"] == "II"


def test_sections_out_of_item_order_are_dropped():
    def section(part, item, start):
        return {"section": f"{part}_{item}", "part": part, "item": item, "start": start}

    in_order = [section("I", "1", 0), section("I", "2", 30), section("II", "1", 40)]
    misplaced = section("II", "3", 10)
    signatures = {"section": "signatures", "part": None, "item": None, "start": 50}
    sections = [in_order[0], misplaced, *in_order[1:], signatures]
    assert filing_text._in_item_order(sections) == [*in_order, signatures]


def _signature_case(block, after):
    text = f"{block}\n\n{after}"
    signatures = {"section": "signatures", "part": None, "item": None, "heading": None,
                  "confidence": 0.7, "start": 0, "end": len(text)}  # fmt: skip
    return text, filing_text._end_signatures_at_block([signatures], text)


def test_text_after_a_signature_block_is_unlabeled():
    block = "SIGNATURES\n\n/s/ A. Person\nChief Executive Officer" + " " * 200
    statements = "Consolidated balance sheets. " * 100 + "/s/ An Auditor LLP" + " audited." * 100
    # The auditor's mark is too far from the block to be part of it.
    text, sections = _signature_case(block + "\nDirector", " " * 3000 + statements)
    assert _names(sections) == ["signatures", "unlabeled"]
    assert "/s/ A. Person" in text[sections[0]["start"] : sections[0]["end"]]
    assert "balance sheets" not in text[sections[0]["start"] : sections[0]["end"]]
    assert sections[0]["end"] == sections[1]["start"] and sections[1]["end"] == len(text)


def test_signature_block_with_a_short_ending_stays_whole():
    _, sections = _signature_case("SIGNATURES\n\n/s/ A. Person" + " " * 200, "Exhibit list.")
    assert _names(sections) == ["signatures"]


def test_signatures_without_marks_are_capped():
    _, sections = _signature_case("SIGNATURES\n\nA. Person", "Statements. " * 2000)
    assert _names(sections) == ["signatures", "unlabeled"]
    assert sections[0]["end"] <= filing_text.MAX_UNMARKED_SIGNATURES


def test_last_section_stops_at_the_heading_that_follows_it():
    item_16 = {"section": "part_iv_item_16", "part": "IV", "item": "16", "heading": "Item 16.",
               "confidence": 0.95, "start": 0}  # fmt: skip
    text = "Item 16. Summary\n\nNone.\n\nSchedule II\nCondensed information. " + "Row of numbers. " * 200
    sections = filing_text._end_signatures_at_block([{**item_16, "end": len(text)}], text)
    assert _names(sections) == ["part_iv_item_16", "unlabeled"]
    assert text[sections[1]["start"] :].lstrip().startswith("Schedule II")


def test_sections_found_when_punctuation_and_layout_differ():
    body = "Item 1.\n\nBUSINESS\n\nCincinnati Financial – Introduction\n\nThe company’s business is insurance."
    text = "Contents\nItem 1. BUSINESS 3\n\nItem 1. | BUSINESS\nCincinnati Financial - Introduction\nThe companys business is insurance."
    found = filing_text._found_sections({"a": FakeSection("1", "I", body)}, "10-K", text)
    assert found[0]["start"] == text.index("Item 1. | BUSINESS")


def test_parse_filing_ranges_cover_every_document(monkeypatch):
    primary = "Cover.\n\nItem 2.02 Results\n\nWe reported earnings for the quarter ended in June."
    exhibit = "Press release text."
    results = {
        "p": (primary, [
            {"section": "unlabeled", "part": None, "item": None, "heading": None, "confidence": None, "start": 0, "end": 8},
            {"section": "item_2_02", "part": None, "item": "2.02", "heading": "Item 2.02", "confidence": 0.7, "start": 8, "end": len(primary)},
        ]),
        "x": (exhibit, [{"section": "unlabeled", "part": None, "item": None, "heading": None, "confidence": None, "start": 0, "end": len(exhibit)}]),
    }  # fmt: skip
    monkeypatch.setattr(filing_text, "parse_document", lambda html, form: results[html])
    text, sections = filing_text.parse_filing([("a.htm", "p"), ("ex99.htm", "x")], "8-K")
    assert _names(sections) == ["unlabeled", "item_2_02", "exhibit"]
    assert sections[-1]["document"] == "ex99.htm" and sections[-1]["heading"] == "ex99.htm"
    assert text[sections[1]["start"] : sections[1]["end"]].startswith("Item 2.02")
    assert text[sections[2]["start"] : sections[2]["end"]] == exhibit


def test_collect_filings_skips_unparseable_filing(monkeypatch, pipeline_dirs):
    filing = _filing("0001-24-000001", "10-K", "2024-11-01")
    monkeypatch.setattr(run.edgar, "get_cik", lambda ticker, cache: 42)
    monkeypatch.setattr(run.edgar, "list_filings", lambda *a: [filing])
    monkeypatch.setattr(run.edgar, "download_filing", lambda cik, f, e: [("a.htm", "<p>x</p>")])

    def broken(docs, form):
        raise ValueError("bad document")

    monkeypatch.setattr(run.filing_text, "parse_filing", broken)
    index = {}
    assert run.collect_filings("AAPL", {"forms": ["10-K"]}, date(2021, 1, 1), index) == 0
    assert index == {}  # not recorded, so the next run tries again


def test_reprocess_filings_rebuilds_text_from_raw(monkeypatch, pipeline_dirs):
    raw = pipeline_dirs / "data/raw/sec/AAPL"
    raw.mkdir(parents=True)
    (raw / "8-K_2024_a__main.htm").write_text("main", encoding="utf-8")  # primary, sorts after ex99
    (raw / "8-K_2024_a__ex99.htm").write_text("exhibit", encoding="utf-8")
    (raw / "8-K_2024_b__other.htm").write_text("other filing", encoding="utf-8")
    text = pipeline_dirs / "data/processed/sec/AAPL/8-K_2024_a.txt"
    text.parent.mkdir(parents=True)
    text.write_text("old", encoding="utf-8")
    row = {
        "ticker": "AAPL",
        "doc_type": "filing",
        "form": "8-K",
        "accession": "a",
        "status": "ok",
        "raw_path": "data/raw/sec/AAPL/8-K_2024_a__main.htm",
        "text_path": "data/processed/sec/AAPL/8-K_2024_a.txt",
    }
    monkeypatch.setattr(
        run.filing_text,
        "parse_filing",
        lambda docs, form: ("+".join(f"{n}={h}" for n, h in docs), [{"section": form}]),
    )

    assert run.reprocess_filings(["MSFT"], {"k": row}) == 0  # other companies are left alone
    assert run.reprocess_filings(["AAPL"], {"k": row}) == 1
    expected = "main.htm=main+ex99.htm=exhibit"  # primary document first
    assert text.read_text(encoding="utf-8") == expected
    sections = text.with_suffix(".sections.json")
    assert json.loads(sections.read_text(encoding="utf-8")) == [{"section": "8-K"}]

    def broken(docs, form):
        raise ValueError("bad document")

    monkeypatch.setattr(run.filing_text, "parse_filing", broken)
    assert run.reprocess_filings(["AAPL"], {"k": row}) == 0
    assert text.read_text(encoding="utf-8") == expected  # old text kept


def test_quarters():
    assert transcripts.quarters(date(2024, 11, 5), date(2025, 4, 1)) == ["2024Q4", "2025Q1", "2025Q2"]


def test_fetch_transcript_rate_limited_and_empty(monkeypatch):
    monkeypatch.setenv("ALPHAVANTAGE_API_KEY", "secret123")
    monkeypatch.setattr(transcripts, "MIN_INTERVAL", 0)
    monkeypatch.setattr(
        http, "get", lambda *a, **k: FakeResponse({"Information": "key secret123 hit 25 per day"})
    )
    with pytest.raises(transcripts.RateLimited) as err:
        transcripts.fetch_transcript("AAPL", "2024Q1")
    assert "secret123" not in str(err.value)
    monkeypatch.setattr(http, "get", lambda *a, **k: FakeResponse({"symbol": "AAPL", "transcript": []}))
    assert transcripts.fetch_transcript("AAPL", "2024Q1") is None


def test_fetch_transcript_retries_per_second_limit(monkeypatch):
    monkeypatch.setenv("ALPHAVANTAGE_API_KEY", "secret123")
    monkeypatch.setattr(transcripts, "MIN_INTERVAL", 0)
    monkeypatch.setattr(transcripts.time, "sleep", lambda s: None)
    replies = iter([
        {"Information": "Please spread out requests (1 request per second)."},
        {"symbol": "AAPL", "transcript": [{"speaker": "A", "content": "hi"}]},
    ])
    monkeypatch.setattr(http, "get", lambda *a, **k: FakeResponse(next(replies)))
    assert transcripts.fetch_transcript("AAPL", "2024Q1")["symbol"] == "AAPL"


def test_transcript_to_text():
    data = {
        "symbol": "AAPL",
        "quarter": "2024Q1",
        "transcript": [{"speaker": "Tim Cook", "title": "CEO", "content": " Hello. "}],
    }
    assert transcripts.transcript_to_text(data).endswith("Tim Cook (CEO): Hello.")


def test_collect_filings_skips_existing(monkeypatch, pipeline_dirs):
    filings = [_filing("0001-24-000001", "10-K", "2024-11-01")]
    downloads = []
    monkeypatch.setattr(run.edgar, "get_cik", lambda ticker, cache: 42)
    monkeypatch.setattr(run.edgar, "list_filings", lambda *a: filings)

    def fake_download(cik, filing, exhibits):
        downloads.append(filing["accessionNumber"])
        return [(filing["primaryDocument"], "<p>Annual report</p>")]

    monkeypatch.setattr(run.edgar, "download_filing", fake_download)
    cfg = {"forms": ["10-K"]}
    index = {}
    assert run.collect_filings("AAPL", cfg, date(2021, 1, 1), index) == 1
    run.save_index(index)
    text = pipeline_dirs / "data/processed/sec/AAPL/10-K_2024-11-01_0001-24-000001.txt"
    assert text.read_text(encoding="utf-8") == "Annual report"

    index = run.load_index()
    assert run.collect_filings("AAPL", cfg, date(2021, 1, 1), index) == 0
    assert downloads == ["0001-24-000001"]


def test_collect_transcripts_budget_and_resume(monkeypatch, pipeline_dirs):
    calls = []

    def fake_fetch(symbol, quarter):
        calls.append((symbol, quarter))
        if quarter == "2020Q1":
            return None
        return {"symbol": symbol, "quarter": quarter, "transcript": [{"speaker": "A", "content": f"Welcome to the {symbol} call."}]}

    monkeypatch.setattr(run.transcripts, "fetch_transcript", fake_fetch)
    qs = ["2020Q1", "2020Q2"]
    today = date(2026, 10, 30)

    # Budget of 3 for 4 (ticker, quarter) pairs: newest quarter first.
    assert run.collect_transcripts(["AAPL", "MSFT"], qs, 3, {}, today) == 2
    assert calls == [("AAPL", "2020Q2"), ("MSFT", "2020Q2"), ("AAPL", "2020Q1")]

    # Next run fetches only what's left; the old not-available quarter is not retried.
    calls.clear()
    assert run.collect_transcripts(["AAPL", "MSFT"], qs, 3, run.load_index(), today) == 0
    assert calls == [("MSFT", "2020Q1")]

    calls.clear()
    run.collect_transcripts(["AAPL", "MSFT"], qs, 3, run.load_index(), today)
    assert calls == []

    with open(pipeline_dirs / "data/processed/index.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == 4
    assert sorted(r["status"] for r in rows) == ["not_available", "not_available", "ok", "ok"]
    assert all("apikey" not in r["source_url"] for r in rows)


def test_write_transcript_status(monkeypatch, pipeline_dirs):
    monkeypatch.setattr(run, "LOG_DIR", pipeline_dirs / "logs")
    index = {
        ("AAPL", "transcript", "2024Q2"): {"status": "ok"},
        ("MSFT", "transcript", "2024Q2"): {"status": "not_available"},
        ("AAPL", "transcript", "2024Q1"): {"status": "ok"},
    }
    path = run.write_transcript_status(["AAPL", "MSFT"], ["2024Q1", "2024Q2"], index, 2)
    text = path.read_text(encoding="utf-8")
    assert "Have: **2** of 4" in text and "Not requested yet: 1" in text
    assert "| 2024Q2 | ✓ | ✗ | 1/2 |" in text
    assert "| 2024Q1 | ✓ | · | 1/2 |" in text
    assert "| **Total** | 2 | 0 | 2/4 |" in text


def test_collect_transcripts_stops_on_rate_limit(monkeypatch, pipeline_dirs):
    def limited(symbol, quarter):
        raise transcripts.RateLimited("limit reached")

    monkeypatch.setattr(run.transcripts, "fetch_transcript", limited)
    assert run.collect_transcripts(["AAPL"], ["2024Q1"], 25, {}, date(2026, 10, 30)) == 0
    assert run.load_index() == {}
