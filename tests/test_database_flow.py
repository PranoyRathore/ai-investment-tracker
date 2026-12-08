"""End-to-end tests against a throwaway Postgres database: storage, search, both analysis
flows with recorded LLM answers, KPI calculation, review and the API. Skipped when
DATABASE_URL isn't set. No API calls: a fake embedder and recorded answers stand in."""

import os
import uuid

import numpy as np
import psycopg
import pytest

from agentic_ai.config import load_dotenv_once

load_dotenv_once()
pytestmark = pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL isn't set")

from agentic_ai.analysis.disclosures import extract, link, timeline  # noqa: E402
from agentic_ai.analysis.kpi_evidence import assess, measure  # noqa: E402
from agentic_ai.analysis.llm import StructuredLLM  # noqa: E402
from agentic_ai.analysis.search import QueryEmbedder, multi_search  # noqa: E402
from agentic_ai.database import connection, documents, passages, runs  # noqa: E402
from agentic_ai.database import disclosures as ddb  # noqa: E402
from agentic_ai.database import measurements  # noqa: E402
from agentic_ai.database.passages import Filters  # noqa: E402
from agentic_ai.ingestion.embed import FakeEmbedder, passage_title  # noqa: E402
from agentic_ai.kpis import calculate, definitions  # noqa: E402

AI_TEXT = ("Our Claims AI assistant now handles first notice of loss for auto claims, cutting "
           "cycle time from 12-15 minutes to 3 minutes.")
STRAIGHT = "Straight-through processing now settles simple property claims without manual handling."
TARGET = "We expect the Claims AI assistant to reduce handling time by 30% by 2026."
BOILER = "We may not successfully adopt artificial intelligence, which could harm our business."
OTHER = "Net written premiums grew 8% and the combined ratio was 92.1%."


@pytest.fixture(scope="module")
def db_url():
    base = os.environ["DATABASE_URL"]
    name = f"ai_test_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(base, autocommit=True) as admin:
        admin.execute(f'CREATE DATABASE "{name}"')
    url = psycopg.conninfo.make_conninfo(base, dbname=name)
    try:
        yield url
    finally:
        connection.close_pool()
        with psycopg.connect(base, autocommit=True) as admin:
            admin.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture(scope="module")
def conn(db_url):
    c = connection.connect(db_url)
    assert len(connection.run_migrations(c)) == len(connection.migration_files())
    assert connection.run_migrations(c) == []  # second run applies nothing
    documents.sync_companies(c, {"TRV": {"name": "Travelers"}, "UNH": {"name": "UnitedHealth"}}, {"TRV": 86312})
    c.commit()
    yield c
    c.close()


def _doc(conn, ticker, doc_type, period, name, texts, section="part_ii_item_7"):
    doc_id = documents.insert(conn, {"ticker": ticker, "doc_type": doc_type, "fiscal_period": period,
                                     "source": "sec_edgar" if doc_type != "earnings_call" else "alpha_vantage",
                                     "source_url": f"https://www.sec.gov/{name}", "raw_path": f"sec/{ticker}/{name}",
                                     "file_name": name, "content_hash": name, "status": "pending"})
    rows = []
    for pos, text in enumerate(texts):
        rows.append({"id": passages.passage_id(name, pos, text), "document_id": doc_id, "ticker": ticker,
                     "doc_type": doc_type, "fiscal_period": period, "published_on": None,
                     "section": section, "speaker": None, "speaker_role": "ceo" if doc_type == "earnings_call" else None,
                     "call_part": None, "page": None, "position": pos, "char_start": 0, "char_end": len(text),
                     "is_table": False, "text": text, "text_hash": passages.text_hash(text)})
    with conn.transaction():
        assert passages.save_passages(conn, rows) == len(rows)
        assert passages.save_passages(conn, rows) == 0  # a retry duplicates nothing
        documents.update(conn, doc_id, status="chunked", passage_count=len(rows))
    return doc_id


@pytest.fixture(scope="module")
def corpus(conn):
    ids = {
        "trv23": _doc(conn, "TRV", "10-K", "2023Q4", "trv23.htm", [TARGET, OTHER, BOILER]),
        "trv25": _doc(conn, "TRV", "earnings_call", "2025Q1", "trv25.json", [AI_TEXT, STRAIGHT, OTHER]),
        "unh25": _doc(conn, "UNH", "10-K", "2025Q4", "unh25.htm", [OTHER, BOILER]),
    }
    emb = FakeEmbedder()
    for doc_id in ids.values():
        todo = passages.to_embed(conn, doc_id)
        vecs = emb.embed_documents([(passage_title(r), r["text"]) for r in todo])
        passages.save_vectors(conn, list(zip([r["id"] for r in todo], vecs)))
        documents.update(conn, doc_id, status="ready")
    conn.commit()
    return ids


def test_storage_and_counts(conn, corpus):
    total, embeddable, embedded = passages.count_for_document(conn, corpus["trv25"])
    assert (total, embeddable, embedded) == (3, 3, 3)
    assert documents.status_counts(conn)["ready"] == 3


def test_keyword_search_handles_case_stems_and_phrases(conn, corpus):
    f = Filters(tickers=["TRV"])
    assert passages.keyword_search(conn, "ai assistant", f)  # "AI" and "ai" match
    assert passages.keyword_search(conn, "settled", f)  # stemming: "settles"
    assert passages.phrase_matches(conn, ["straight-through processing"], f)
    assert not passages.keyword_search(conn, "assistant", Filters(tickers=["UNH"]))


def test_hybrid_search_finds_meaning_and_respects_filters(conn, corpus):
    qe = QueryEmbedder(FakeEmbedder())
    rows = passages.hybrid_search(conn, "claims handled without manual work", qe(None, "claims handled without manual work"),
                                  Filters(document_ids=[corpus["trv25"]]))
    assert rows and {r["document_id"] for r in rows} == {corpus["trv25"]}
    assert any(r["vec_rank"] for r in rows)
    result = multi_search(conn, ["automation of claims"], Filters(tickers=["TRV"]), qe, terms=["artificial intelligence"])
    assert any("artificial intelligence" in r["text"] for r in result.rows)  # always kept
    keyword_only = passages.hybrid_search(conn, "premiums", None, Filters(tickers=["UNH"]))
    assert keyword_only and keyword_only[0]["vec_rank"] is None


def test_foreign_keys_protect_citations(conn, corpus):
    pid = passages.keyword_search(conn, "premiums", Filters(document_ids=[corpus["unh25"]]))[0]["id"]
    run_id = runs.start_run(conn, "test")
    ddb.insert(conn, {"document_id": corpus["unh25"], "passage_id": pid, "passage_text_hash": "x", "run_id": run_id,
                      "ticker": "UNH", "exact_quote": OTHER, "disclosure_type": "strategy", "quote_verified": False})
    conn.commit()
    with pytest.raises((psycopg.errors.ForeignKeyViolation, psycopg.errors.RestrictViolation)):
        conn.execute("DELETE FROM passages WHERE id = %s", (pid,))
    conn.rollback()
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        ddb.insert(conn, {"document_id": corpus["unh25"], "passage_id": "missing", "passage_text_hash": "x",
                          "ticker": "UNH", "exact_quote": "x", "disclosure_type": "strategy"})
    conn.rollback()


class Recorded:
    """Replays recorded LLM answers by looking for a key phrase in the prompt."""

    def __init__(self, schema, answers, default=None):
        self.schema, self.answers, self.calls = schema, answers, 0
        self.default = default or {}

    def __call__(self, system, user):
        self.calls += 1
        for phrase, answer in self.answers.items():
            if phrase in user:
                return self.schema.model_validate(answer(user) if callable(answer) else answer), 100, 20
        return self.schema.model_validate(self.default), 50, 5


def _ref(user: str, phrase: str) -> int:
    """The passage number in a batched prompt that contains the phrase."""
    for block in user.split("### Passage ")[1:]:
        if phrase in block:
            return int(block.split(" ", 1)[0])
    return 1


def _extract_answer(user):
    out = []
    if "Claims AI assistant now handles" in user:
        out.append({"passage_ref": _ref(user, "Claims AI assistant now"), "exact_quote": AI_TEXT,
                    "disclosure_type": "outcome", "summary": "Travelers stated its Claims AI assistant cut cycle time.",
                    "initiative_name": "Claims AI assistant", "initiative_stage": "rollout", "scope": "ai_specific",
                    "metric_name": "cycle time", "metric_value": 80, "metric_unit": "percent",
                    "direction": "decrease", "confidence": 0.9})
    if "reduce handling time by 30%" in user:
        out.append({"passage_ref": _ref(user, "reduce handling time"), "exact_quote": TARGET,
                    "disclosure_type": "target", "summary": "Travelers set a handling time target.",
                    "initiative_name": "Claims AI Assistant", "scope": "ai_specific", "metric_name": "handling time",
                    "metric_value": 30, "metric_unit": "percent", "direction": "decrease",
                    "is_forward_looking": True, "confidence": 0.8})
        out.append({"passage_ref": _ref(user, "reduce handling time"), "exact_quote": "We promise AI magic.",
                    "disclosure_type": "strategy", "summary": "invented", "confidence": 0.3})
    return {"disclosures": out}


def test_disclosure_flow_end_to_end(conn, corpus):
    cfg = {"model": "test-model", "prompt_version": "t1", "per_minute": 1000}
    lexicon = extract.load_lexicon()
    vkey = extract.version_key(cfg, lexicon)
    run_id = runs.start_run(conn, "extract")
    fake = Recorded(extract.ExtractionAnswer, {"Claims AI": _extract_answer, "handling time": _extract_answer})
    llm = StructuredLLM(conn, "extract", cfg, extract.ExtractionAnswer, run_id, invoke=fake)
    qe = QueryEmbedder(FakeEmbedder())
    for key in ("trv23", "trv25"):
        doc = documents.get(conn, corpus[key])
        extract.extract_document(conn, doc, "Travelers", llm, lexicon, qe, run_id, vkey)
        conn.commit()
    visible, total = ddb.list_visible(conn, {"tickers": ["TRV"]})
    assert total == 2  # the invented quote failed the check and is hidden
    hidden = conn.execute("SELECT count(*) AS n FROM disclosures WHERE NOT quote_verified AND ticker = 'TRV'").fetchone()
    assert hidden["n"] == 1
    calls = fake.calls

    # A second run with the same settings reuses every answer and duplicates nothing.
    for key in ("trv23", "trv25"):
        extract.extract_document(conn, documents.get(conn, corpus[key]), "Travelers", llm, lexicon, qe, run_id, vkey)
        conn.commit()
    assert fake.calls == calls and llm.cached >= 1
    assert ddb.list_visible(conn, {"tickers": ["TRV"]})[1] == 2

    # Linking: the two names differ only in case, so they become one initiative without the LLM.
    linker = link.Linker(conn, None, {"candidates": 5, "auto_match": 0.92, "auto_new": 0.55}, FakeEmbedder(), run_id)
    stats = linker.link_company("TRV")
    assert stats["new"] == 1 and stats["auto"] == 1
    initiative_id = conn.execute("SELECT id FROM initiatives WHERE ticker = 'TRV'").fetchone()["id"]

    result = timeline.build_company(conn, "TRV", run_id)
    assert result["target_pairs"] == 1
    statuses = [e["status"] for e in conn.execute(
        "SELECT status FROM initiative_status_events WHERE initiative_id = %s ORDER BY fiscal_period", (initiative_id,))]
    assert statuses == ["announced", "rollout"]
    company = timeline.company_timeline(conn, "TRV", {"quiet_quarters": 4})
    assert company[0]["status"] == "rollout"


def test_kpi_flow_end_to_end(conn, corpus):
    kpi = definitions.load("base_score")
    cfg = {"model": "test-model", "prompt_version": "a1", "per_minute": 1000}
    run_id = runs.start_run(conn, "assess")
    good = lambda user: {"score": 1, "rationale": "Production AI in claims.",  # noqa: E731
                         "quotes": [{"passage_ref": _ref(user, "Claims AI assistant now"), "exact_quote": AI_TEXT}]}
    bad = {"score": 1, "rationale": "Invented.", "quotes": [{"passage_ref": 1, "exact_quote": "Not in the text at all."}]}
    fake = Recorded(assess.CriterionAnswer, {"Criterion: Does the company have any AI projects in production": good,
                                             "Criterion: Does the company currently run an enterprise AI platform": bad},
                    default={"score": 0})
    llm = StructuredLLM(conn, "assess", cfg, assess.CriterionAnswer, run_id, invoke=fake)
    qe = QueryEmbedder(FakeEmbedder())
    stats = assess.assess_company(conn, kpi, "TRV", "Travelers", "2025", llm, qe, run_id)
    assert stats["criteria"] == 30 and stats["unverified"] == 1
    calls = fake.calls
    again = assess.assess_company(conn, kpi, "TRV", "Travelers", "2025", llm, qe, run_id)
    assert fake.calls == calls and again["unchanged"] == 30
    # Evidence for 2023 can't use the 2025 call.
    assert all(r["fiscal_period"] <= "2023Q4" for r in passages.keyword_search(
        conn, "claims", assess.evidence_filters("TRV", "2023")))

    m_cfg = {"model": "test-model", "prompt_version": "m1", "per_minute": 1000}
    teg_kpi = definitions.load("time_efficiency_gain")
    m_answer = lambda user: {"measurements": [{  # noqa: E731
        "passage_ref": _ref(user, "Claims AI assistant now"), "what_changed": "time", "achieved": True, "workflow": "Auto claims first notice of loss",
        "time_before": {"low": 12, "high": 15, "unit": "minutes"}, "time_after": {"value": 3, "unit": "minutes"},
        "time_type": "C", "exact_quote": AI_TEXT, "attribution": "ai",
        "attribution_evidence": "Our Claims AI assistant", "own_process": True}, {
        # Same passage, judged not credited to technology: stored for auditing, never counted.
        "passage_ref": _ref(user, "Claims AI assistant now"), "what_changed": "time", "achieved": True, "workflow": "Seasonal staffing",
        "time_before": {"value": 15, "unit": "minutes"}, "time_after": {"value": 3, "unit": "minutes"},
        "time_type": "C", "exact_quote": AI_TEXT, "attribution": "not_stated", "own_process": True}, {
        # Credited to AI, but the linking words aren't in the text: not counted.
        "passage_ref": _ref(user, "Claims AI assistant now"), "what_changed": "time", "achieved": True, "workflow": "Invented attribution",
        "published_reduction_pct": None, "time_before": {"value": 15, "unit": "minutes"},
        "time_after": {"value": 3, "unit": "minutes"}, "time_type": "T", "exact_quote": AI_TEXT,
        "attribution": "ai", "attribution_evidence": "our new robot fleet", "own_process": True}, {
        # A forecast, judged not achieved: not counted.
        "passage_ref": _ref(user, "Claims AI assistant now"), "what_changed": "time", "achieved": False,
        "workflow": "Forecast", "published_reduction_pct": None, "time_before": {"value": 15, "unit": "minutes"},
        "time_after": {"value": 3, "unit": "minutes"}, "time_type": "C", "exact_quote": AI_TEXT,
        "attribution": "ai", "attribution_evidence": "Our Claims AI assistant", "own_process": True}]}
    m_llm = StructuredLLM(conn, "measure", m_cfg, measure.MeasureAnswer, run_id,
                          invoke=Recorded(measure.MeasureAnswer, {"Claims AI assistant now": m_answer}))
    out = measure.measure_company(conn, teg_kpi, "TRV", "Travelers", m_llm, qe, run_id)
    assert out["inserted"] == 4 and out["failed_checks"] == 0 and out["counted"] == 1
    assert [m["workflow"] for m in measurements.usable(conn, "time_efficiency_gain", "TRV")] == [
        "Auto claims first notice of loss"]
    conn.commit()

    calc_run = runs.start_run(conn, "kpis")
    base = calculate.calculate(conn, kpi, "TRV", calc_run)
    assert base[0]["status"] == "computed" and base[0]["value"] == 4.0  # one production criterion: 1 x 20 x 0.20
    teg = calculate.calculate(conn, teg_kpi, "TRV", calc_run)
    assert (teg[0]["value_low"], teg[0]["value_high"], teg[0]["evidence_grade"]) == (75, 80, "A")
    nd = calculate.calculate(conn, teg_kpi, "UNH", calc_run)
    assert nd[0]["evidence_grade"] == "ND"


def test_api_reads_and_reviews(db_url, conn, corpus, monkeypatch):
    from fastapi.testclient import TestClient

    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("EMBEDDER", "fake")
    connection.close_pool()
    from agentic_ai.api.main import app

    client = TestClient(app)
    data = client.get("/api/disclosures", params={"ticker": "TRV"}).json()
    assert data["total"] == 2
    d = data["items"][0]
    src = client.get(f"/api/disclosures/{d['id']}/source").json()
    assert src["quote_found"] and src["passage_text"][src["quote_start"]:src["quote_end"]] == d["exact_quote"]
    assert src["link"].startswith("https://www.sec.gov/") or src["link"].startswith("/document/")
    assert client.get("/api/companies/TRV").json()["initiatives"]
    assert client.get("/api/search", params={"q": "claims cycle time", "ticker": "TRV"}).json()["passages"]
    assert client.get("/api/overview").json()["cells"]
    csv_text = client.get("/api/disclosures.csv", params={"ticker": "TRV"}).text
    assert "exact_quote" in csv_text.splitlines()[0] and "Claims AI assistant" in csv_text

    values = client.get("/api/kpis/base_score").json()["values"]
    lineage = client.get(f"/api/kpi-values/{values[0]['id']}/lineage").json()
    assert len(lineage["criterion_scores"]) == 30

    queue = client.get("/api/reviews/queue").json()
    assert queue["counts"].get("criterion_score")
    score = next(i for i in queue["items"] if i["kind"] == "criterion_score" and i["priority"] < 0.2)
    r = client.post("/api/reviews", json={"target_type": "criterion_score", "target_key": score["key"],
                                          "decision": "edited", "edits": {"score": 0.5}})
    assert r.status_code == 200
    new_value = client.get("/api/kpis/base_score").json()["values"][0]["value"]
    assert new_value == 6.0  # 1 + 0.5 integration points: 1.5 x 20 x 0.20, recalculated on review
    r = client.post("/api/reviews", json={"target_type": "disclosure", "target_key": str(d["id"]),
                                          "decision": "rejected"})
    assert r.status_code == 200
    assert client.get("/api/disclosures", params={"ticker": "TRV"}).json()["total"] == 1
    history = client.get(f"/api/reviews/history/disclosure/{d['id']}").json()
    assert history[0]["decision"] == "rejected" and history[0]["before_json"]["review_status"] == "unreviewed"
    for page in ("/", "/company/TRV", "/kpis", "/search", "/review"):
        assert client.get(page).status_code == 200
    connection.close_pool()


def test_vectors_survive_as_numpy(conn, corpus):
    row = conn.execute("SELECT embedding FROM passages WHERE embedding IS NOT NULL LIMIT 1").fetchone()
    from agentic_ai.analysis.disclosures.link import as_array

    assert as_array(row["embedding"]).shape == (768,)


def test_model_change_clears_old_vectors_and_refreshes_initiatives(conn, corpus):
    from agentic_ai.ingestion.queue import reset_other_model_vectors

    documents.update(conn, corpus["unh25"], embedding_model="old-model", status="ready")
    conn.execute("UPDATE initiatives SET embedding_model = 'old-model'")
    conn.commit()
    result = reset_other_model_vectors(conn, "fake-embedder")
    assert result["documents"] == 1 and result["passages"] == 2 and result["initiatives"] >= 1
    doc = documents.get(conn, corpus["unh25"])
    assert doc["status"] == "chunked" and doc["embedded_count"] == 0
    assert passages.count_for_document(conn, corpus["unh25"])[2] == 0
    assert passages.count_for_document(conn, corpus["trv25"])[2] == 3  # other documents untouched
    assert reset_other_model_vectors(conn, "fake-embedder")["documents"] == 0  # nothing left to clear

    linker = link.Linker(conn, None, {"candidates": 5}, FakeEmbedder(), None)
    existing = [dict(i) for i in link.idb.active_for_company(conn, "TRV")]
    linker._refresh_vectors(existing)
    conn.commit()
    rows = conn.execute("SELECT embedding_model FROM initiatives WHERE ticker = 'TRV'").fetchall()
    assert rows and all(r["embedding_model"] == "fake-embedder" for r in rows)


def test_quote_may_run_across_a_chunk_boundary_in_the_same_section(conn, corpus):
    from agentic_ai.analysis.search import locate, with_context
    from agentic_ai.api import services

    texts = ["Our claims team now uses advanced analytics and geospatial tools.",
             "We resolved 90% of catastrophe claims within 30 days this year. Results were strong."]
    doc_id = _doc(conn, "TRV", "10-Q", "2025Q2", "split.htm", texts)
    other = _doc(conn, "TRV", "10-Q", "2025Q3", "split2.htm", texts[:1], section="part_i_item_1a")
    _doc_rows = conn.execute("SELECT * FROM passages WHERE document_id = %s ORDER BY position", (doc_id,)).fetchall()
    first, second = _doc_rows
    quote = "advanced analytics and geospatial tools. We resolved 90% of catastrophe claims within 30 days"
    assert "[continues]" in with_context(conn, second, 1)
    assert locate(conn, quote, second, 1)["id"] == second["id"]
    assert locate(conn, "Results were strong and analytics helped.", second, 1) is None
    src = services.source(conn, second["id"], quote)
    assert src["quote_found"] and src["passage_text"].startswith("Our claims team")
    assert other  # a different section's passage is never joined
    conn.rollback()


def test_judge_drops_are_hidden_and_queued_until_approved(conn, corpus):
    from agentic_ai.analysis.disclosures.judge import Judge, JudgeVerdict
    from agentic_ai.database import reviews

    cfg = {"model": "judge-model", "prompt_version": "j1", "per_minute": 1000, "kept_examples": 0, "rejected_examples": 0}
    todo = ddb.for_judging(conn, "TRV", cfg["model"], cfg["prompt_version"])
    assert todo  # earlier tests may have reviewed some; reviewed rows are never judged
    # The first is dropped, any others kept.
    answers = [JudgeVerdict(verdict="drop", problem="no_technology", reason="x")] +         [JudgeVerdict(verdict="keep")] * (len(todo) - 1)
    verdicts = iter(answers)
    j = Judge(conn, cfg, runs.start_run(conn, "judge"), None, precedents=[],
              invoke=lambda s, u: (next(verdicts), 10, 2))
    for d in todo:
        ddb.set_judgment(conn, d["id"], j(d, "Travelers").model_dump(), cfg["model"], cfg["prompt_version"])
    conn.commit()
    dropped, kept = todo[0]["id"], {d["id"] for d in todo[1:]}
    visible = {d["id"] for d in ddb.list_visible(conn, {"tickers": ["TRV"]})[0]}
    assert kept <= visible and dropped not in visible
    queued = {int(r["key"]) for r in reviews.queue(conn, kind="disclosure", ticker="TRV")}
    assert dropped in queued and not (kept & queued)
    assert ddb.for_judging(conn, "TRV", cfg["model"], cfg["prompt_version"]) == []  # nothing judged twice
    ddb.apply_review(conn, dropped, "approved", None)
    conn.commit()
    assert dropped in {d["id"] for d in ddb.list_visible(conn, {"tickers": ["TRV"]})[0]}


def test_code_rules_mark_filing_boilerplate(conn, corpus):
    from agentic_ai.analysis.disclosures import boilerplate

    cfg = {"sections": {"10-K": ["part_i_item_1a"]}, "forward_looking_phrases": ["forward-looking statement"],
           "bullet_share": 0.5, "look_back": 6, "about_blocks": True}
    texts = ["Some of the statements below are forward-looking statements. Factors include:",
             "• catastrophe losses;\n\n• executing on our innovation agenda with respect to artificial intelligence;",
             "• the impact of changing climate conditions;\n\n• our use of data and analytics;",
             "Page 3 of 6\n\nAbout Travelers\n\nTravelers uses analytics and technology to serve customers.",
             "We rolled out a generative AI claims assistant to 5,000 adjusters this quarter."]
    doc_id = _doc(conn, "TRV", "8-K", "2025Q2", "fls.htm", texts, section="exhibit")
    rows = conn.execute("SELECT * FROM passages WHERE document_id = %s ORDER BY position", (doc_id,)).fetchall()
    got = [boilerplate.classify(conn, r, cfg) for r in rows]
    assert got[:4] == ["forward-looking statements", "forward-looking statements list",
                       "forward-looking statements list", "press release 'About' section"]
    assert got[4] is None
    risk = _doc(conn, "TRV", "10-K", "2025Q4", "risk.htm", ["AI may fail and harm our business."], section="part_i_item_1a")
    row = conn.execute("SELECT * FROM passages WHERE document_id = %s", (risk,)).fetchone()
    assert boilerplate.classify(conn, row, cfg) == "section: Risk Factors"
    conn.rollback()


def test_identical_quotes_reuse_decisions_and_queue_once(conn, corpus):
    from agentic_ai.analysis.disclosures.judge import reuse_decision
    from agentic_ai.database import reviews

    text = "We continue to invest in technology, including AI, across the company."
    ids = []
    for n, period in enumerate(["2024Q1", "2024Q2", "2024Q3"]):
        doc_id = _doc(conn, "UNH", "8-K", period, f"rep{n}.htm", [text], section="exhibit")
        pid = conn.execute("SELECT id FROM passages WHERE document_id = %s", (doc_id,)).fetchone()["id"]
        ids.append(ddb.insert(conn, {"document_id": doc_id, "passage_id": pid, "ticker": "UNH", "fiscal_period": period,
                                     "exact_quote": text if n != 1 else text.replace("company.", "company!"),
                                     "disclosure_type": "strategy", "quote_verified": True,
                                     "passage_text_hash": "x"}))
    model, version = "judge-model", "rep-test"
    ddb.set_judgment(conn, ids[0], {"verdict": "drop", "problem": "boilerplate", "reason": "repeated", "confidence": 0.9},
                     model, version)
    d1 = ddb.get(conn, ids[1])
    assert reuse_decision(conn, d1, model, version) == "judge"  # punctuation differences still match
    assert ddb.get(conn, ids[1])["judge_verdict"] == "drop" and ddb.get(conn, ids[1])["decision_copied_from"] == ids[0]
    queued = [r for r in reviews.queue(conn, kind="disclosure", ticker="UNH", limit=500) if r["quote"].startswith("We continue")]
    assert len(queued) == 1 and queued[0]["title"].startswith("(3 identical)")
    # A reviewer's decision on one copy is reused for the next identical quote.
    ddb.apply_review(conn, ids[0], "approved", None)
    reviews.record(conn, "disclosure", ids[0], "approved", None, None, None)
    assert reuse_decision(conn, ddb.get(conn, ids[2]), model, version) == "review"
    assert ddb.get(conn, ids[2])["review_status"] == "approved"
    conn.rollback()


def test_review_tools_cards_bulk_undo_and_checks(db_url, conn, corpus, monkeypatch):
    from fastapi.testclient import TestClient

    from agentic_ai.database import assessments
    from agentic_ai.database import initiatives as idb

    monkeypatch.setenv("DATABASE_URL", db_url)
    monkeypatch.setenv("EMBEDDER", "fake")
    connection.close_pool()
    from agentic_ai.api.main import app

    client = TestClient(app)
    texts = ["We launched an AI underwriting assistant for small commercial accounts.",
             "The AI underwriting assistant now handles 40% of submissions."]
    doc_id = _doc(conn, "TRV", "10-Q", "2025Q3", "card.htm", texts)
    pids = [r["id"] for r in conn.execute("SELECT id FROM passages WHERE document_id = %s ORDER BY position", (doc_id,))]
    ini = idb.create(conn, "TRV", "AI underwriting assistant", "Assistant for underwriters", "underwriting",
                     "ai_specific", None, None, None)
    ids = [ddb.insert(conn, {"document_id": doc_id, "passage_id": pid, "passage_text_hash": "x", "ticker": "TRV",
                             "fiscal_period": "2025Q3", "exact_quote": t, "disclosure_type": "deployment",
                             "quote_verified": True}) for pid, t in zip(pids, texts)]
    for i in ids:
        ddb.set_link(conn, i, ini, 0.9, "proposed")
        ddb.set_judgment(conn, i, {"verdict": "keep", "problem": "none", "reason": "", "confidence": 0.9}, "m", "j")
    conn.commit()
    cards = client.get("/api/reviews/queue", params={"kind": "initiative"}).json()["items"]
    assert any(c["key"] == str(ini) for c in cards)

    # Approving the card with only the first disclosure ticked: the second is unlinked.
    r = client.post("/api/reviews", json={"target_type": "initiative", "target_key": str(ini), "decision": "approved",
                                          "edits": {"disclosure_ids": [ids[0]]}})
    assert r.status_code == 200
    first, second = ddb.get(conn, ids[0]), ddb.get(conn, ids[1])
    conn.commit()
    assert first["review_status"] == "approved" and first["link_status"] == "confirmed"
    assert second["initiative_id"] is None and second["link_status"] == "rejected"
    top = client.get("/api/reviews/recent").json()[0]
    assert top["target_type"] == "initiative" and top["follow_ons"] == 2

    # One undo reverses the card and both follow-ons; a second undo is refused.
    assert client.post(f"/api/reviews/{top['id']}/undo").json()["undone"] == 3
    assert client.post(f"/api/reviews/{top['id']}/undo").status_code == 400
    assert idb.get(conn, ini)["review_status"] == "proposed"
    assert ddb.get(conn, ids[0])["review_status"] == "unreviewed" and ddb.get(conn, ids[1])["initiative_id"] == ini
    conn.commit()

    # Bulk reject, then undo the whole action at once.
    bulk = client.post("/api/reviews/bulk", json={"items": [{"target_type": "disclosure", "target_key": str(i)} for i in ids],
                                                  "decision": "rejected"}).json()
    assert all(ddb.get(conn, i)["review_status"] == "rejected" for i in ids)
    conn.commit()
    client.post(f"/api/reviews/{bulk['review_id']}/undo")
    assert all(ddb.get(conn, i)["review_status"] == "unreviewed" for i in ids)
    conn.commit()

    # A criterion score the second check agrees with leaves the queue; a disagreement stays, with its reason.
    scores = [s for s in assessments.list_scores(conn, "base_score", "TRV") if s["review_status"] == "unreviewed"
              and (s["score"] == 0 or s["evidence_verified"])][:2]
    assessments.set_check(conn, scores[0]["id"], "agree", scores[0]["score"], "fine", "m", "c1")
    assessments.set_check(conn, scores[1]["id"], "disagree", 1.0, "evidence is strong", "m", "c1")
    conn.commit()
    queued = {i["key"]: i for i in client.get("/api/reviews/queue", params={"kind": "criterion_score", "limit": 500}).json()["items"]}
    assert str(scores[0]["id"]) not in queued and queued[str(scores[1]["id"])]["problem"] == "check disagrees"
    assert client.get(f"/api/assessments/{scores[1]['id']}").json()["check_score"] == 1.0
    connection.close_pool()


def test_monitoring_counts_reviewer_overturns(conn, corpus):
    from agentic_ai.database import monitoring, reviews

    reviews.record(conn, "disclosure", 1, "approved", {"judge_verdict": "drop"}, {}, None)
    reviews.record(conn, "disclosure", 2, "rejected", {"judge_verdict": "keep"}, {}, None)
    reviews.record(conn, "disclosure", 3, "approved", {"judge_verdict": "drop"}, {}, "Same text as disclosure #1")
    reviews.record(conn, "criterion_score", 4, "edited", {"check_verdict": "disagree", "check_score": 0.5},
                   {"reviewed_score": 0.5}, None)
    t = monitoring.totals([dict(r) for r in monitoring.agreement(conn)])
    assert t["judge_drops_reviewed"] == 1 and t["judge_drops_overturned"] == 1  # the automatic copy isn't counted
    assert t["judge_keeps_overturned"] == 1
    assert t["check_disagreements_reviewed"] == 1 and t["check_disagreements_right"] == 1
    conn.rollback()


def test_new_documents_go_to_both_workflows_once(conn, corpus, monkeypatch):
    from datetime import date, timedelta

    from agentic_ai.analysis import run as analysis
    from agentic_ai.ingestion import watch

    today = date.today()
    waiting = {d["id"] for d in analysis.awaiting_analysis(conn, today)}
    assert {corpus["trv23"], corpus["trv25"]} <= waiting   # ready documents first seen today
    assert analysis.awaiting_analysis(conn, today + timedelta(days=1)) == []   # older documents are left alone
    ctx = analysis.Context(conn, analysis.options(tickers=["TRV"], doc_ids={corpus["trv25"]}), FakeEmbedder())
    assert [d["id"] for d in ctx.documents("TRV")] == [corpus["trv25"]]       # extraction reads only the new one

    worker = watch.Worker(embed=False, once=False)
    worker.analysis = {"documents_since": today, "quiet_minutes": 10, "retry_minutes": 60}
    worker.analyse = True
    passes = []

    def fake(c, docs, embedder=None):
        passes.append([d["id"] for d in docs])
        if len(passes) == 1:
            raise RuntimeError("402 credits used up")
        run_id = runs.start_run(c, analysis.AUTO_STAGE)
        for d in docs:
            runs.mark_stage_done(c, d["id"], analysis.AUTO_STAGE, "auto", run_id)
        c.commit()
        return {"documents": len(docs)}

    monkeypatch.setattr(analysis, "analyse_documents", fake)
    worker.last_activity = watch.time.monotonic()
    assert worker.analyse_due(conn) == 0 and passes == []                     # still within the quiet period
    worker.last_activity = float("-inf")
    assert worker.analyse_due(conn) == 0 and len(passes) == 1                 # failed: paused, nothing marked
    assert worker.analyse_due(conn) == 0 and len(passes) == 1                 # no retry before retry_minutes
    worker.analysis_paused_until = 0
    assert worker.analyse_due(conn) == len(waiting) and passes[1] == passes[0]           # the same documents again
    assert worker.analyse_due(conn) == 0 and len(passes) == 2                 # each document runs once
    assert analysis.awaiting_analysis(conn, today) == []
    conn.execute("DELETE FROM stage_progress WHERE stage = %s", (analysis.AUTO_STAGE,))
    conn.commit()


def test_invalid_document_listed_in_config_loses_its_passages(conn, monkeypatch):
    from agentic_ai.ingestion import queue
    doc_id = _doc(conn, "TRV", "earnings_call", "2024Q2", "wrong.json", ["Welcome to another company's results call."])
    conn.commit()
    entry = {"raw_path": "sec/TRV/wrong.json", "content_hash": "wrong.json", "reason": "another company's call"}
    monkeypatch.setattr(queue, "cached_config", lambda name: {"invalid_documents": [entry]})
    assert queue.apply_invalid_documents(conn) == 1
    doc = documents.get(conn, doc_id)
    assert doc["status"] == "invalid" and doc["last_error"] == "another company's call"
    assert passages.count_for_document(conn, doc_id)[0] == 0
    assert queue.apply_invalid_documents(conn) == 0  # already marked
    # A corrected file under the same path has another hash and is left alone.
    monkeypatch.setattr(queue, "cached_config", lambda name: {"invalid_documents": [{**entry, "content_hash": "other"}]})
    assert queue.apply_invalid_documents(conn) == 0
    conn.rollback()
