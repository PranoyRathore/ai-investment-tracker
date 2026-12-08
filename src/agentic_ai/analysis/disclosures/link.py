"""Disclosure -> initiative matching (disclosure flow, stage 8).

Each company's disclosures are processed from oldest to newest. Easy cases are settled in
code: the same name or alias, or a very close embedding, links automatically; nothing close
proposes a new initiative. Only the cases in between go to the LLM, which compares the
disclosure with a short list of the closest initiatives. Low-confidence links go to review.
"""

import logging
import re

import numpy as np
import psycopg
from pydantic import BaseModel, Field

from agentic_ai.analysis.llm import StructuredLLM
from agentic_ai.config import load_prompt
from agentic_ai.database import disclosures as ddb
from agentic_ai.database import initiatives as idb

log = logging.getLogger("agentic_ai.analysis")
STAGE = "link"


class LinkDecision(BaseModel):
    match_id: int | None = Field(default=None, description="Id of the matching program, or null")
    confidence: float = Field(default=0.5, ge=0, le=1)
    canonical_name: str | None = None
    reason: str = ""


def name_key(name: str | None) -> str:
    words = re.findall(r"[a-z0-9]+", (name or "").lower())
    stop = {"the", "our", "a", "an", "program", "programme", "initiative", "platform", "of", "and"}
    return " ".join(w for w in words if w not in stop)


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9]+", (text or "").lower()) if len(w) > 2}


def as_array(v) -> np.ndarray | None:
    """Vectors read from Postgres may arrive as pgvector Vector objects."""
    if v is None:
        return None
    if hasattr(v, "to_numpy"):
        v = v.to_numpy()
    return np.asarray(v, dtype=np.float32)


def similarity(a_vec, b_vec, a_text: str, b_text: str) -> float:
    """Cosine similarity of the vectors when both exist, else word overlap (Jaccard)."""
    a, b = as_array(a_vec), as_array(b_vec)
    if a is not None and b is not None:
        denom = float(np.linalg.norm(a) * np.linalg.norm(b)) or 1.0
        return float(np.dot(a, b)) / denom
    wa, wb = _words(a_text), _words(b_text)
    return len(wa & wb) / len(wa | wb) if wa and wb else 0.0


def _initiative_text(i: dict) -> str:
    return " ".join([i["name"], *(i.get("aliases") or []), i.get("description") or ""])


def _disclosure_text(d: dict) -> str:
    return f"{d['initiative_name']}: {d.get('summary') or ''}"


class Linker:
    def __init__(self, conn: psycopg.Connection, llm: StructuredLLM | None, stage_cfg: dict,
                 embedder=None, run_id: int | None = None):
        self.conn, self.llm, self.cfg, self.embedder, self.run_id = conn, llm, stage_cfg, embedder, run_id
        self.stats = {"auto": 0, "new": 0, "llm_match": 0, "llm_new": 0}

    def _embed(self, text: str):
        if self.embedder is None:
            return None
        try:
            return self.embedder.embed_documents([("", text)])[0]
        except Exception as e:  # noqa: BLE001 - fall back to word overlap
            log.warning("link embedding failed, using word overlap: %s", e)
            self.embedder = None
            return None

    def _refresh_vectors(self, existing: list[dict]) -> None:
        """Give every initiative a vector from the current model, so all candidates are
        compared in the same space (a model change clears the old vectors)."""
        if self.embedder is None:
            return
        for i in existing:
            if i["embedding"] is None or i.get("embedding_model") != self.embedder.model:
                vec = self._embed(f"{i['name']}: {i.get('description') or ''}")
                if vec is None:
                    return
                idb.set_embedding(self.conn, i["id"], vec, self.embedder.model)
                i["embedding"], i["embedding_model"] = vec, self.embedder.model

    def _new_initiative(self, d: dict, name: str, vec, confidence: float) -> int:
        new_id = idb.create(self.conn, d["ticker"], name, d.get("summary"), d.get("business_function"),
                            d.get("scope"), self.run_id, vec,
                            self.embedder.model if self.embedder is not None else None)
        if name_key(name) != name_key(d["initiative_name"]):
            idb.add_alias(self.conn, new_id, d["initiative_name"])
        ddb.set_link(self.conn, d["id"], new_id, confidence, "proposed")
        return new_id

    def link_company(self, ticker: str) -> dict:
        system = load_prompt("link.md")
        self.stats = {"auto": 0, "new": 0, "llm_match": 0, "llm_new": 0}  # counts for this company only
        pending = ddb.for_linking(self.conn, ticker)
        for d in pending:
            existing = idb.active_for_company(self.conn, ticker)
            d_text = _disclosure_text(d)
            key = name_key(d["initiative_name"])
            exact = next((i for i in existing
                          if key and key in {name_key(n) for n in [i["name"], *(i["aliases"] or [])]}), None)
            if exact:
                ddb.set_link(self.conn, d["id"], exact["id"], 0.95, "proposed")
                self.stats["auto"] += 1
                self.conn.commit()
                continue
            self._refresh_vectors(existing)
            vec = self._embed(d_text)
            scored = sorted(
                ((similarity(vec, i["embedding"], d_text, _initiative_text(i)), i) for i in existing),
                key=lambda x: -x[0],
            )[: self.cfg.get("candidates", 5)]
            best = scored[0][0] if scored else 0.0
            if not scored or best < self.cfg.get("auto_new", 0.55):
                self._new_initiative(d, d["initiative_name"], vec, 0.9)
                self.stats["new"] += 1
            elif best >= self.cfg.get("auto_match", 0.92):
                ddb.set_link(self.conn, d["id"], scored[0][1]["id"], round(best, 3), "proposed")
                idb.add_alias(self.conn, scored[0][1]["id"], d["initiative_name"])
                self.stats["auto"] += 1
            elif self.llm is None:
                # Without an LLM, the in-between cases become new initiatives for review.
                self._new_initiative(d, d["initiative_name"], vec, 0.5)
                self.stats["new"] += 1
            else:
                decision = self._ask(system, d, [i for _, i in scored])
                ids = {i["id"] for _, i in scored}
                if decision.match_id in ids:
                    ddb.set_link(self.conn, d["id"], decision.match_id, decision.confidence, "proposed")
                    idb.add_alias(self.conn, decision.match_id, d["initiative_name"])
                    self.stats["llm_match"] += 1
                else:
                    self._new_initiative(d, decision.canonical_name or d["initiative_name"], vec,
                                         decision.confidence)
                    self.stats["llm_new"] += 1
            self.conn.commit()
        return {"ticker": ticker, "disclosures": len(pending), **self.stats}

    def _ask(self, system: str, d: dict, candidates: list[dict]) -> LinkDecision:
        lines = [
            f"New disclosure ({d['fiscal_period']}):",
            f"  program name as written: {d['initiative_name']}",
            f"  summary: {d.get('summary') or ''}",
            f"  quote: {d['exact_quote']}",
            "",
            "Existing programs:",
        ]
        for i in candidates:
            aliases = ", ".join(i["aliases"] or []) or "none"
            lines.append(f"- id {i['id']}: {i['name']} (other names: {aliases}). {i.get('description') or ''}")
        answer, _, _ = self.llm(system, "\n".join(lines))
        return answer
