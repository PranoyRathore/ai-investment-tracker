"""Unit tests for the pure parts of the analysis: quote checks, segmentation, KPI arithmetic,
timelines and linking helpers. No database and no API calls."""

import json

import pytest

from agentic_ai.analysis import verify
from agentic_ai.analysis.disclosures import link, timeline
from agentic_ai.ingestion import segment
from agentic_ai.ingestion.embed import FakeEmbedder, RateLimiter, passage_title
from agentic_ai.ingestion.queue import fiscal_period_for
from agentic_ai.kpis import definitions, formula, rubric, teg

# --- quote and number checks -------------------------------------------------------------


def test_quote_check_forgives_only_edgartools_rewrites():
    passage = "We’ve deployed AI—across claims—to 10,000 adjusters.  It works."
    assert verify.quote_in_passage("We've deployed AI - across claims - to 10,000 adjusters.", passage)
    assert verify.quote_in_passage("we’ve deployed ai—across claims—to 10,000 adjusters", passage)
    assert not verify.quote_in_passage("We deployed AI across claims to 10,000 adjusters.", passage)
    assert not verify.quote_in_passage("AI", passage)  # too short to mean anything


def test_numbers_must_appear_in_quote():
    quote = "Cycle time fell from 12–15 minutes to 3 minutes, cut by more than 20%, and in half for others."
    assert verify.numbers_in_quote([12, 15, 3, 20, 50], quote)
    assert not verify.numbers_in_quote([4], quote)
    assert verify.number_in_quote(None, quote)
    assert verify.number_in_quote(1500, "about 1,500 hours")


# --- segmentation ------------------------------------------------------------------------


def test_chunking_merges_short_splits_long_and_marks_tables():
    rule = segment.Rule(min_chars=50, target_chars=200, max_chars=300)
    long_para = " ".join(f"Sentence number {i} says something about AI." for i in range(20))
    table = "  Revenue          2025      2024\n  Claims            100       90\n  ────────────────"
    text = f"Heading\n\nShort one.\n\n{long_para}\n\nCaption\n\n{table}\n\nTail."
    chunks = segment.chunk_range(text, 0, len(text), rule)
    texts = [text[s:e] for s, e, _ in chunks]
    assert texts[0].startswith("Heading\n\nShort one.")          # short neighbours merged
    assert all(e - s <= rule.max_chars for s, e, t in chunks if not t)
    tables = [text[s:e] for s, e, t in chunks if t]
    assert len(tables) == 1 and tables[0].startswith("Caption")  # caption stays with its table
    assert texts[-1].endswith("Tail.")


def test_filing_passages_are_exact_slices_within_sections():
    text = "Intro text that is long enough to stand alone as a passage." * 5 + "\n\nItem 1A. Risk\n\nRisk text " * 3
    split = text.index("Item 1A")
    sections = [{"section": "unlabeled", "start": 0, "end": split, "document": "a.htm"},
                {"section": "part_i_item_1a", "start": split, "end": len(text), "document": "a.htm"},
                {"section": "exhibit", "start": 0, "end": 10, "document": "ex99.htm"}]
    rows = segment.segment_filing(text, sections, "a.htm", segment.Rule())
    assert {r["section"] for r in rows} == {"unlabeled", "part_i_item_1a"}
    for r in rows:
        assert text[r["char_start"]:r["char_end"]] == r["text"]
        sec = next(s for s in sections if s["section"] == r["section"])
        assert sec["start"] <= r["char_start"] and r["char_end"] <= sec["end"]


def test_transcript_segmentation_roles_parts_and_text():
    from agentic_ai.data_pipeline.transcripts import transcript_to_text

    data = {"symbol": "TRV", "quarter": "2025Q1", "transcript": [
        {"speaker": "Operator", "title": "Operator", "content": "Welcome to the call."},
        {"speaker": "Alan", "title": "Chairman and CEO", "content": "We deployed AI to all claims staff this year. " * 3},
        {"speaker": "Dan", "title": "CFO", "content": "Expenses improved."},
        {"speaker": "Jane", "title": "Analyst, KBW", "content": "How much did you spend on AI?"},
        {"speaker": "Alan", "title": "Chairman and CEO", "content": "Hundreds of millions on technology."},
    ]}
    text, rows = segment.segment_transcript(data, segment.Rule())
    assert text == transcript_to_text(data)  # same text as the pipeline's processed .txt
    assert [r["speaker_role"] for r in rows] == ["ceo", "cfo", "analyst", "ceo"]  # no operator
    assert [r["call_part"] for r in rows] == ["prepared_remarks", "prepared_remarks", "qa", "qa"]
    for r in rows:
        assert text[r["char_start"]:r["char_end"]] == r["text"]


def test_generic_segmenter_keeps_headings_as_context():
    text = "Our AI Program\n\n" + "We use machine learning to triage claims faster. " * 10 + "\n\nResults\n\nIt helped."
    rows = segment.segment_generic(text, segment.Rule(min_chars=60, target_chars=800, max_chars=1200))
    assert rows[0]["text"].startswith("Our AI Program")
    assert all(text[r["char_start"]:r["char_end"]] == r["text"] for r in rows)


@pytest.mark.parametrize("form,report,filed,expected", [
    ("10-K", "2025-12-31", "2026-02-12", "2025Q4"),
    ("10-Q", "2025-06-30", "2025-07-30", "2025Q2"),
    ("8-K", None, "2025-04-17", "2025Q1"),
    ("8-K", None, "2025-01-20", "2024Q4"),
])
def test_fiscal_periods(form, report, filed, expected):
    from datetime import date

    assert fiscal_period_for(form, date.fromisoformat(report) if report else None,
                             date.fromisoformat(filed)) == expected


def test_passage_title_and_fake_embedder():
    title = passage_title({"company": "Travelers", "doc_type": "10-K", "fiscal_period": "2025Q4",
                           "section": "part_i_item_1a"})
    assert title == "Travelers, 10-K 2025Q4, Risk Factors"
    e = FakeEmbedder()
    a, b, c = e.embed_documents([("", "AI claims automation"), ("", "automation of claims with AI"),
                                 ("", "dividends and share repurchases")])
    assert a @ b > a @ c


def test_rate_limiter_waits_for_the_window():
    now = [0.0]
    slept = []
    limiter = RateLimiter(10, clock=lambda: now[0], sleep=lambda s: (slept.append(s), now.__setitem__(0, now[0] + s)))
    limiter.acquire(6)
    limiter.acquire(4)
    limiter.acquire(5)  # must wait until the first batch leaves the 60-second window
    assert slept and now[0] >= 60


# --- KPIs ----------------------------------------------------------------------------------


def test_kpi_definitions_load_and_validate(tmp_path):
    kpis = definitions.load_all()
    assert set(kpis) >= {"base_score", "time_efficiency_gain"}
    assert len(definitions.criteria(kpis["base_score"])) == 30
    bad = dict(kpis["base_score"], dimensions={"data": {"weight": 0.5, "criteria": {"x": {"question": "?"}}}})
    with pytest.raises(definitions.DefinitionError, match="add up"):
        definitions.validate(bad)
    (tmp_path / "k.yaml").write_text("id: k\nname: K\nmethod: magic\n")
    with pytest.raises(definitions.DefinitionError, match="Unknown method"):
        definitions.load_all(tmp_path)


def test_formula_engine_is_safe():
    assert formula.evaluate("(a - b) / a * 100", {"a": 12, "b": 3}) == 75
    assert formula.names("x / y + max(x, 1)") == {"x", "y"}
    with pytest.raises(formula.FormulaError, match="missing input: b"):
        formula.evaluate("a / b", {"a": 1})
    with pytest.raises(formula.FormulaError, match="division by zero"):
        formula.evaluate("a / b", {"a": 1, "b": 0})
    with pytest.raises(formula.FormulaError):
        formula.evaluate("__import__('os')", {})


def test_teg_ranges_bounds_grades():
    r = teg.result_for({"before_low": 12, "before_high": 15, "before_unit": "minutes",
                        "after_value": 3, "after_unit": "minutes", "time_type": "T"})
    assert (r["value_low"], r["value_high"], r["evidence_grade"], r["label"]) == (75, 80, "A", "TEG-T")
    assert teg.display(r) == "75%–80%"
    r = teg.result_for({"before_value": 2, "before_unit": "hours", "after_value": 30, "after_unit": "minutes"})
    assert r["value"] == 75
    r = teg.result_for({"reduction_value": 20, "reduction_bound": "more_than", "time_type": "C"})
    assert (r["evidence_grade"], teg.display(r), r["evidence_tier"]) == ("B", ">20%", "reported")
    assert teg.result_for({"time_type": "W"})["evidence_grade"] == "ND"


def test_teg_merges_repeats_and_never_averages():
    base = {"before_value": 10, "before_unit": "days", "after_value": 2, "after_unit": "days",
            "time_type": "C", "review_status": "unreviewed", "document_id": 1, "published_on": None}
    rows = [{**base, "id": 1, "workflow": "Claims intake"},
            {**base, "id": 2, "workflow": "claims intake", "document_id": 2},
            {**base, "id": 3, "workflow": "Prior authorization", "after_value": 5}]
    results = teg.company_results(rows)
    assert len(results) == 2
    intake = next(r for r in results if r["workflow"] == "Claims intake")
    assert intake["value"] == 80 and len(intake["inputs"]) == 2
    assert teg.company_results([])[0]["evidence_grade"] == "ND"


def _scores(kpi, value=1.0, **overrides):
    rows = []
    for i, (d, c, _) in enumerate(definitions.criteria(kpi)):
        rows.append({"id": i, "dimension": d, "criterion": c, "score": value, "no_evidence": value == 0,
                     "evidence_verified": True, "review_status": "unreviewed", "reviewed_score": None,
                     **overrides.get(c, {})})
    return rows


def test_rubric_arithmetic():
    kpi = definitions.load("base_score")
    full = rubric.compute(kpi, "TRV", "2025", _scores(kpi, 1.0))
    assert full["value"] == 100 and all(v == 100 for v in full["details"]["dimensions"].values())
    half = rubric.compute(kpi, "TRV", "2025", _scores(kpi, 0.5))
    assert half["value"] == 50
    # One data criterion edited to 0 by a reviewer: data drops to 80, the total by 0.25 x 20 = 5.
    edited = _scores(kpi, 1.0, large_historical_data={"review_status": "edited", "reviewed_score": 0})
    assert rubric.compute(kpi, "TRV", "2025", edited)["value"] == 95
    # A positive score whose quotes failed the check counts as 0.
    unverified = _scores(kpi, 1.0, data_governance={"evidence_verified": False})
    out = rubric.compute(kpi, "TRV", "2025", unverified)
    assert out["value"] == 95 and out["details"]["quote_check_failed"] == 1
    missing = rubric.compute(kpi, "TRV", "2025", _scores(kpi)[:10])
    assert missing["status"] == "not_computable" and "20 of 30" in missing["reason"]


# --- timeline and linking --------------------------------------------------------------------


def test_status_events_follow_disclosures():
    items = [
        {"id": 1, "fiscal_period": "2023Q1", "disclosure_type": "strategy", "initiative_stage": None},
        {"id": 2, "fiscal_period": "2023Q3", "disclosure_type": "deployment", "initiative_stage": "pilot"},
        {"id": 3, "fiscal_period": "2024Q1", "disclosure_type": "deployment", "initiative_stage": "pilot"},
        {"id": 4, "fiscal_period": "2024Q2", "disclosure_type": "outcome", "initiative_stage": None},
    ]
    events = timeline.build_events(items)
    assert [(e["status"], e["disclosure_id"]) for e in events] == [
        ("announced", 1), ("pilot", 2), ("outcome_reported", 4)]


def test_gone_quiet_needs_covered_quarters():
    full = {"has_filing": True, "has_call": True}
    filing_only = {"has_filing": True, "has_call": False}
    events = [{"status": "rollout"}]
    quarters = ["2024Q2", "2024Q3", "2024Q4", "2025Q1", "2025Q2"]
    covered = {q: full for q in quarters}
    assert timeline.current_status(events, ["2024Q1"], covered, "2025Q2")["status"] == "gone_quiet"
    thin = {q: filing_only for q in quarters}
    assert timeline.current_status(events, ["2024Q1"], thin, "2025Q2")["status"] == "insufficient_data"
    assert timeline.current_status(events, ["2024Q1"], thin, "2025Q2", rule="filing_or_call")["status"] == "gone_quiet"
    assert timeline.current_status(events, ["2025Q1"], covered, "2025Q2")["status"] == "rollout"


def test_repeated_paragraph_does_not_reset_the_clock():
    items = [{"fiscal_period": "2023Q4", "exact_quote": "We use AI in claims."},
             {"fiscal_period": "2024Q4", "exact_quote": "We use AI in claims."}]
    assert timeline.mention_periods(items, repeats_reset_clock=False) == ["2023Q4"]
    assert timeline.mention_periods(items, repeats_reset_clock=True) == ["2023Q4", "2024Q4"]


def test_targets_pair_with_later_outcomes():
    items = [{"id": 1, "fiscal_period": "2023Q1", "disclosure_type": "target", "metric_name": "handling time"},
             {"id": 2, "fiscal_period": "2024Q1", "disclosure_type": "outcome", "metric_name": "Handling time"}]
    assert timeline.pair_targets(items) == [{"target": 1, "outcome": 2, "confidence": 0.8}]


def test_link_helpers():
    assert link.name_key("The Innovation 2.0 Program") == link.name_key("innovation 2.0")
    assert link.similarity(None, None, "AI claims triage", "claims triage with AI") > 0.5


def test_llm_schemas_round_trip():
    from agentic_ai.analysis.disclosures.extract import ExtractionAnswer
    from agentic_ai.analysis.kpi_evidence.assess import CriterionAnswer

    a = ExtractionAnswer.model_validate({"disclosures": [{"passage_ref": 1, "exact_quote": "x", "disclosure_type": "outcome",
                                                          "summary": "s", "confidence": 0.9}]})
    assert json.loads(a.model_dump_json())["disclosures"][0]["scope"] == "ai_specific"
    assert CriterionAnswer(score=0.6).score == 0.5


def test_teg_bounds_from_bounded_times():
    m = {"before_value": 8, "before_unit": "hours", "before_bound": "more_than",
         "after_value": 30, "after_unit": "seconds", "after_bound": "less_than", "time_type": "S"}
    r = teg.result_for(m)
    assert r["bound"] == "more_than" and teg.display(r) == ">99.9%"


def test_status_never_steps_back_except_after_a_pause():
    items = [
        {"id": 1, "fiscal_period": "2024Q1", "disclosure_type": "deployment", "initiative_stage": "scaled"},
        {"id": 2, "fiscal_period": "2024Q2", "disclosure_type": "deployment", "initiative_stage": "rollout"},
        {"id": 3, "fiscal_period": "2024Q3", "disclosure_type": "deployment", "initiative_stage": "paused_or_ended"},
        {"id": 4, "fiscal_period": "2025Q1", "disclosure_type": "deployment", "initiative_stage": "pilot"},
    ]
    assert [e["status"] for e in timeline.build_events(items)] == ["scaled", "paused_or_ended", "pilot"]


def test_worker_chunks_everything_before_embedding(monkeypatch):
    from agentic_ai.ingestion import watch

    monkeypatch.setenv("EMBEDDER", "fake")
    docs = {1: "pending", 2: "pending", 3: "chunked"}
    calls = []

    def due(conn, statuses, limit=200):
        return [{"id": i, "status": s, "ticker": "TRV", "doc_type": "10-K", "file_name": f"{i}"}
                for i, s in docs.items() if s in statuses]

    def process(conn, doc, embedder, limiter, budget, stages):
        calls.append((doc["id"], stages))
        docs[doc["id"]] = "chunked" if "embed" not in stages else "ready"
        return docs[doc["id"]]

    class Conn:
        def commit(self):
            pass

    monkeypatch.setattr(watch.documents, "due", due)
    monkeypatch.setattr(watch.queue, "process", process)
    worker = watch.Worker(once=True)
    worker.process_due(Conn())
    assert [c[0] for c in calls[:2]] == [1, 2] and all("embed" not in c[1] for c in calls[:2])
    assert all("embed" in c[1] for c in calls[2:]) and set(docs.values()) == {"ready"}


def test_local_embedder_keeps_input_order(monkeypatch):
    import numpy as np

    from agentic_ai.ingestion import embed

    class StubModel:
        def embed(self, texts, batch_size=32):
            assert texts == sorted(texts, key=len)  # embedded shortest first
            for t in texts:
                v = np.zeros(4, dtype=np.float32)
                v[len(t) % 4] = 1.0
                yield v

        def query_embed(self, queries):
            yield np.ones(4, dtype=np.float32)

    local = embed.LocalEmbedder.__new__(embed.LocalEmbedder)
    local.model, local.dimensions, local.batch_size = "stub", 4, 32
    local.document_format, local.client = "{text}", StubModel()
    items = [("", "abcdef"), ("", "a"), ("", "abc")]
    out = local.embed_documents(items)
    assert [int(np.argmax(v)) for v in out] == [6 % 4, 1 % 4, 3 % 4]
    assert np.isclose(np.linalg.norm(local.embed_query("q")), 1.0)


def test_daily_llm_quota_stops_without_retrying():
    from agentic_ai.analysis import llm as llm_mod
    from agentic_ai.analysis.disclosures.extract import ExtractionAnswer

    calls = []

    def invoke(system, user):
        calls.append(1)
        raise RuntimeError("429 RESOURCE_EXHAUSTED {'quotaId': 'GenerateRequestsPerDayPerProjectPerModel-FreeTier', "
                           "'quotaValue': '500'} {'retryDelay': '7200s'}")

    obj = llm_mod.StructuredLLM.__new__(llm_mod.StructuredLLM)
    obj.stage, obj._invoke = "extract", invoke
    obj.limiter = llm_mod.RateLimiter(1000)
    with pytest.raises(llm_mod.DailyQuotaExhausted, match="500 requests a day.*2.0 hours"):
        obj._call_with_retry("s", "u")
    assert len(calls) == 1
    assert ExtractionAnswer  # schema import still works


def test_judge_finds_closest_past_decisions():
    from agentic_ai.analysis.disclosures.judge import JudgeVerdict, Precedent, embed_precedents, nearest

    emb = FakeEmbedder()
    pool = [Precedent(1, "Tariffs raised auto loss costs this quarter.", "rejected", "not AI"),
            Precedent(2, "We deployed generative AI to summarize claim files for adjusters.", "kept"),
            Precedent(3, "Our AI claims tool now handles first notice of loss.", "kept")]
    embed_precedents(pool, emb)
    vec = emb.embed_documents([("", "Generative AI now summarizes claim files for our adjusters.")])[0]
    top = nearest(pool, vec, k=2)
    assert [p.id for _, p in top][0] == 2
    assert all(p.id != 2 for _, p in nearest(pool, vec, k=2, exclude={2}))
    assert nearest(pool, vec, k=5, min_similarity=1.01) == []
    assert JudgeVerdict(verdict="drop", problem="no_technology").confidence == 0.5


def test_judge_examples_show_both_sides_and_skip_weak_matches():
    from agentic_ai.analysis.disclosures.judge import Precedent, balanced_examples, embed_precedents

    emb = FakeEmbedder()
    pool = [Precedent(1, "We deployed generative AI to summarize claim files.", "kept"),
            Precedent(2, "Generative AI summarizes claim files for adjusters.", "kept"),
            Precedent(3, "We regularly improve our technology systems and claim files.", "rejected"),
            Precedent(4, "Tariffs raised auto loss costs.", "rejected")]
    embed_precedents(pool, emb)
    vec = emb.embed_documents([("", "Generative AI now summarizes claim files.")])[0]
    picked = balanced_examples(pool, vec, kept=1, rejected=1)
    assert {p.decision for _, p in picked} == {"kept", "rejected"}
    assert balanced_examples(pool, vec, kept=3, rejected=2, min_similarity=1.01) == []


def test_atomic_write_keeps_old_file_when_interrupted(tmp_path, monkeypatch):
    import os

    from agentic_ai import fileio

    target = tmp_path / "sec" / "TRV" / "10-K_2025.htm"
    fileio.atomic_write_text(target, "first\nversion")
    assert target.read_bytes() == b"first" + os.linesep.encode() + b"version"  # same bytes as Path.write_text

    def crash(tmp, path, attempts=5):
        raise OSError("disk full")

    monkeypatch.setattr(fileio, "replace_file", crash)
    with pytest.raises(OSError):
        fileio.atomic_write_text(target, "second version")
    assert target.read_text() == "first\nversion"  # the old file is untouched
    assert [p.name for p in target.parent.iterdir()] == ["10-K_2025.htm"]  # no temporary file left behind


def test_atomic_write_temp_names_are_never_watched():
    from pathlib import Path

    from agentic_ai.ingestion import queue

    assert not queue.is_watched(Path(queue.RAW_DIR) / "sec" / "TRV" / ".10-K_2025.htm.1234.tmp")


# --- evals -------------------------------------------------------------------------------------


def test_eval_matching_is_one_to_one_and_forgives_quote_length():
    from agentic_ai.evals.matching import match, overlap

    labels = [{"quote": "We rolled out an AI claims assistant to 5,000 adjusters."},
              {"quote": "Technology spending will exceed $1.5 billion."}]
    outputs = [{"exact_quote": "Last year was strong. We rolled out an AI claims assistant to 5,000 adjusters."},
               {"exact_quote": "We rolled out an AI claims assistant to 5,000 adjusters."},
               {"exact_quote": "Tariffs raised loss costs."}]
    assert overlap(labels[0]["quote"], outputs[0]["exact_quote"]) == 1.0  # one contains the other
    pairs = match(labels, outputs)
    assert len(pairs) == 1 and pairs[0][0] == 0  # each label used once; the tariff sentence matches nothing


def test_eval_metrics_keep_their_counts():
    from agentic_ai.evals import metrics

    r = metrics.prf(tp=17, fp=5, fn=3)
    assert r["precision"] == {"value": 0.7727, "num": 17, "den": 22}
    assert r["recall"]["value"] == 0.85 and r["f1"] == 0.8095
    assert metrics.show(r["recall"]) == "85% (17/20)"
    assert metrics.show(metrics.rate(0, 0)) == "n/a (no items)"
    # Labels: A, B, C together and D alone. System: A+B and C+D (a wrong merge).
    pw = metrics.pairwise({"A": 1, "B": 1, "C": 1, "D": 2}, {"A": "x", "B": "x", "C": "y", "D": "y"})
    assert (pw["tp"], pw["fp"], pw["fn"]) == (1, 1, 2)
    rk = metrics.ranking([1, 2, None, 4])
    assert rk["recall_at_10"]["num"] == 3 and rk["mrr"] == round((1 + 0.5 + 0.25) / 4, 4)


def test_answer_set_and_hard_cases_load():
    from agentic_ai.evals import answers

    a = answers.load()
    assert a.documents and all(d.status in ("draft", "verified") for d in a.documents)
    assert {"HIG", "HUM"} <= set(a.tickers)
    assert sum(len(d.required()) for d in a.documents if d.label_disclosures) >= 10
    cases = answers.load_hard_cases()
    assert {c["expect"] for c in cases} == {"keep", "drop"}


def test_answer_set_problems_are_reported(tmp_path):
    from agentic_ai.evals import answers

    bad = tmp_path / "a.yaml"
    bad.write_text("documents:\n  - raw_path: x/Y/z.json\n    disclosures:\n      - quote: hi\n        type: wrong\n", encoding="utf-8")
    with pytest.raises(answers.AnswerSetError, match="type must be one of"):
        answers.load(bad)


def test_scorecard_compares_with_previous_run():
    from agentic_ai.evals.run import _flat

    now = {"G1": {"extractor": {"precision": {"value": 0.8, "num": 8, "den": 10}, "f1": 0.75}}}
    assert _flat(now) == {"G1.extractor.precision": 0.8, "G1.extractor.f1": 0.75}


@pytest.mark.parametrize("quote, expected", [
    ("We are rolling out an AI assistant for underwriters.", "ai_specific"),
    ("Our AI-enabled capabilities give underwriters faster insights.", "ai_specific"),
    ("We use generative AI tools in claims.", "ai_specific"),
    ("Our growth is supported by predictive models that guide underwriters.", "ai_specific"),
    ("We continue to invest in technology, data and artificial intelligence.", "ai_and_digital"),
    ("Our goals include leveraging automation and AI.", "ai_and_digital"),
    ("Our AI initiatives build on an existing platform.", "ai_and_digital"),
    ("We deepen API connectivity with HR platforms.", "broad_technology"),
    ("We are one of the digital leaders in small business.", "broad_technology"),
    ("Anomaly detection helps us react to claims trends faster.", "broad_technology"),
    ("AIG reported results for the quarter.", "broad_technology"),   # not the word AI
    ("It is what it is.", "broad_technology"),                          # not IT
])
def test_scope_from_quote_words(quote, expected):
    from agentic_ai.analysis.disclosures import scope
    assert scope.classify(quote) == expected


def test_keyword_query_keeps_ai():
    from agentic_ai.database.passages import _any_words
    assert _any_words("Has the company adopted responsible-AI principles?").split(" or ") == [
        "Has", "the", "company", "adopted", "responsible", "AI", "principles"]
    assert "it" not in _any_words("is it ML or not").split(" or ")


def test_evidence_drops_passages_repeated_across_years():
    from agentic_ai.analysis.kpi_evidence.assess import drop_repeats
    risk = "Our use of artificial intelligence presents regulatory and legal challenges that could affect our business"
    rows = [
        {"id": "a", "document_id": 1, "fiscal_period": "2023Q4", "text": risk},
        {"id": "b", "document_id": 2, "fiscal_period": "2025Q4", "text": "Additionally, " + risk + " and reputation."},
        {"id": "c", "document_id": 2, "fiscal_period": "2025Q4", "text": "Our AI Center of Enablement approves use cases."},
        {"id": "d", "document_id": 2, "fiscal_period": "2025Q4", "text": risk + " in 2025."},  # same document: kept
    ]
    assert [r["id"] for r in drop_repeats(rows, 8)] == ["b", "c", "d"]
    assert [r["id"] for r in drop_repeats(rows, 1)] == ["a"]


def test_teg_converts_faster_to_time_saved():
    assert teg.less_time(40, "faster") == 28.57          # 40% faster: 1 / 1.4 of the time
    assert teg.less_time(100, "faster") == 50.0          # twice as fast: half the time
    assert teg.less_time(40, "less_time") == 40 and teg.less_time(40, None) == 40
    r = teg.result_for({"reduction_value": 40, "reduction_kind": "faster", "reduction_bound": "about", "time_type": "T"})
    assert (r["value"], r["bound"], r["evidence_grade"]) == (28.57, "about", "B")


def test_teg_counts_only_own_ai_or_digital_savings():
    from agentic_ai.analysis.kpi_evidence.measure import Measurement, counts
    base = {"passage_ref": 1, "workflow": "claims", "exact_quote": "q", "published_reduction_pct": 30,
            "what_changed": "time", "achieved": True}
    assert counts(Measurement(**base, attribution="ai", own_process=True))
    assert counts(Measurement(**base, attribution="digital", own_process=True))
    assert not counts(Measurement(**base, attribution="not_stated", own_process=True))
    assert not counts(Measurement(**base, attribution="ai", own_process=False))
    assert not counts(Measurement(**{**base, "what_changed": "volume"}, attribution="ai", own_process=True))
    assert not counts(Measurement(**{**base, "what_changed": "productivity"}, attribution="ai", own_process=True))
    assert not counts(Measurement(**{**base, "achieved": False}, attribution="ai", own_process=True))
    ranged = {**base, "published_reduction_pct": None, "reduction_low": 50, "reduction_high": 90}
    assert counts(Measurement(**ranged, attribution="ai", own_process=True))
    single_time = {**base, "published_reduction_pct": None, "time_after": {"value": 20, "unit": "seconds"}}
    assert not counts(Measurement(**single_time, attribution="digital", own_process=True))
    with pytest.raises(ValueError):  # the LLM must judge attribution; there is no default
        Measurement(**base, own_process=True)


def test_teg_percentage_range():
    r = teg.result_for({"reduction_low": 50, "reduction_high": 90, "reduction_kind": "less_time", "time_type": "C"})
    assert (r["value_low"], r["value_high"], r["value"], teg.display(r)) == (50.0, 90.0, None, "50%–90%")
    r = teg.result_for({"reduction_low": 40, "reduction_high": 100, "reduction_kind": "faster", "time_type": "T"})
    assert (r["value_low"], r["value_high"]) == (28.57, 50.0)


def test_teg_forecast_before_number_is_not_a_result():
    from agentic_ai.analysis.kpi_evidence.measure import forecast_before_number
    assert forecast_before_number("Our targeted use of AI is expected to cut time to therapy in half on average.")
    assert forecast_before_number("We will reduce handle time by 30% by 2027.")
    assert not forecast_before_number("AI-enabled research has shortened appeal cycle times by 26%, "
                                      "and we expect this to accelerate in 2027.")
    assert not forecast_before_number("With early results showing more than a 30% reduction in average handle time.")


def test_transcript_must_name_the_company():
    from agentic_ai.data_pipeline.transcripts import names_company
    call = lambda text: {"transcript": [{"speaker": "Operator", "content": text}]}  # noqa: E731
    assert names_company(call("Welcome to Centene's second quarter earnings call."), "CNC", "Centene")
    assert not names_company(call("Welcome to the Woodside Energy Group half-year results."), "CNC", "Centene")
    assert names_company(call("Welcome to Anthem's fourth quarter earnings call."), "ELV", "Elevance Health", ["Anthem"])
    assert names_company(call("Welcome to the W. R. Berkley call."), "WRB", "W. R. Berkley")
    # A common-word ticker only counts in capitals, so "all of us" isn't Allstate.
    assert not names_company(call("Thank you all for joining."), "ALL", "Allstate")


def test_financial_evidence_uses_only_the_scored_year():
    from agentic_ai.analysis.kpi_evidence.assess import dimension_filters
    kpi = definitions.load("base_score")
    fin = dimension_filters(kpi, "financial", "HUM", "2025")
    data = dimension_filters(kpi, "data", "HUM", "2025")
    assert (fin.period_from, fin.period_to) == ("2025Q1", "2025Q4")
    assert (data.period_from, data.period_to) == (None, "2025Q4")


def test_extraction_stores_null_text_as_empty():
    from agentic_ai.analysis.disclosures.extract import ExtractedDisclosure
    d = ExtractedDisclosure(passage_ref=1, exact_quote="q", disclosure_type="deployment", summary="s",
                            amount_text="null", metric_name="None", metric_unit=" N/A ", initiative_stage="null",
                            direction="null", business_function="claims")
    assert (d.amount_text, d.metric_name, d.metric_unit, d.initiative_stage, d.direction) == (None,) * 5
    assert d.business_function == "claims"


def test_one_command_pipeline_runs_steps_in_order_and_stops_on_failure(monkeypatch):
    from agentic_ai import pipeline
    calls = []
    monkeypatch.setitem(pipeline.STEP_FUNCTIONS, "download", lambda t, e: calls.append(("download", t)))
    monkeypatch.setitem(pipeline.STEP_FUNCTIONS, "ingest", lambda t, e: calls.append(("ingest", t)))
    monkeypatch.setitem(pipeline.STEP_FUNCTIONS, "analyse", lambda t, e: calls.append(("analyse", t)))
    assert pipeline.run(pipeline.STEPS, ["TRV"]) == 0
    assert calls == [("download", ["TRV"]), ("ingest", ["TRV"]), ("analyse", ["TRV"])]

    calls.clear()
    def broken(t, e):
        raise RuntimeError("credits used up")
    monkeypatch.setitem(pipeline.STEP_FUNCTIONS, "ingest", broken)
    assert pipeline.run(pipeline.STEPS) == 1
    assert calls == [("download", None)]  # analysis never started after the failed step


def test_one_command_pipeline_options_and_analysis_order(monkeypatch):
    from agentic_ai import pipeline
    seen = []
    monkeypatch.setattr(pipeline, "run", lambda steps, tickers, estimate: seen.append((steps, tickers, estimate)) or 0)
    monkeypatch.setattr("agentic_ai.ingestion.watch.setup_logging", lambda name: None)
    for argv in (["--skip", "download"], ["--only", "analyse", "--tickers", "trv"], ["--estimate"]):
        with pytest.raises(SystemExit):
            pipeline.main(argv)
    assert seen == [(["ingest", "analyse"], None, False), (["analyse"], ["TRV"], False),
                    (["download", "ingest", "analyse"], None, True)]
    runs = pipeline.analysis_runs(["TRV"])
    assert runs[0] == ["--flow", "kpis", "--tickers", "TRV"]
    assert [r[3] for r in runs[1:]] == ["earnings_call", "10-K", "10-Q", "8-K"]
