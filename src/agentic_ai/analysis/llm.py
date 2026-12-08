"""Structured LLM calls with a cache, token counts and pacing.

Every LLM step goes through `StructuredLLM`: the model fills a Pydantic schema, the answer
is saved in `extraction_results` under a hash of (stage, input, model, prompt version), and
the same input is never sent twice. Tests pass `invoke=` to replay recorded answers without
any API call.
"""

import hashlib
import json
import logging
import time
from typing import Callable, TypeVar

import psycopg
from pydantic import BaseModel

from agentic_ai.database import runs
from agentic_ai.ingestion.embed import RateLimiter

log = logging.getLogger("agentic_ai.analysis")
T = TypeVar("T", bound=BaseModel)

_limiters: dict[str, RateLimiter] = {}


def cache_key(stage: str, model: str, prompt_version: str, system: str, user: str) -> str:
    payload = json.dumps([stage, model, prompt_version, system, user], ensure_ascii=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


OPENROUTER_URL = "https://openrouter.ai/api/v1"


def chat_model(model_name: str, **options):
    """A LangChain chat model from a "<provider>:<model-id>" name. "openrouter:<model-id>"
    (such as "openrouter:google/gemini-3.5-flash-lite") goes through OpenRouter's
    OpenAI-compatible API with OPENROUTER_API_KEY from .env; anything else goes to
    init_chat_model, such as "google_genai:gemini-3.5-flash-lite" with GOOGLE_API_KEY."""
    from langchain.chat_models import init_chat_model

    if model_name.startswith("openrouter:"):
        import os

        key = os.getenv("OPENROUTER_API_KEY")
        if not key:
            raise RuntimeError("OPENROUTER_API_KEY is not set in .env.")
        return init_chat_model(f"openai:{model_name.split(':', 1)[1]}", base_url=OPENROUTER_URL,
                               api_key=key, **options)
    return init_chat_model(model_name, **options)


def _default_invoke(stage_cfg: dict, schema: type[T]) -> Callable[[str, str], tuple[T, int, int]]:
    options = {"max_tokens": stage_cfg.get("max_tokens", 4000)}
    if stage_cfg.get("temperature") is not None:  # some models use fixed sampling settings
        options["temperature"] = stage_cfg["temperature"]
    model = chat_model(stage_cfg["model"], **options)
    if stage_cfg["model"].startswith("openrouter:"):
        # Tool calling is the structured-output method OpenRouter supports most widely.
        method = stage_cfg.get("structured_method", "function_calling")
        structured = model.with_structured_output(schema, include_raw=True, method=method)
    else:
        structured = model.with_structured_output(schema, include_raw=True)

    def invoke(system: str, user: str):
        result = structured.invoke([("system", system), ("human", user)])
        parsed = result.get("parsed")
        if parsed is None:
            raise ValueError(f"Model returned no valid {schema.__name__}: {result.get('parsing_error')}")
        usage = getattr(result.get("raw"), "usage_metadata", None) or {}
        return parsed, int(usage.get("input_tokens", 0)), int(usage.get("output_tokens", 0))

    return invoke


class DailyQuotaExhausted(RuntimeError):
    """The model's daily request quota is used up; retrying before the reset can't help."""


def _daily_quota_message(text: str) -> str | None:
    if "PerDay" not in text and "per day" not in text.lower():
        return None
    import re

    quota = re.search(r"quotaValue': '(\d+)'", text)
    delay = re.search(r"retryDelay': '(\d+)s'", text)
    parts = ["The LLM's daily request quota is used up"]
    if quota:
        parts.append(f"(limit {quota.group(1)} requests a day for this model)")
    if delay:
        parts.append(f"; it resets in about {int(delay.group(1)) / 3600:.1f} hours")
    return " ".join(parts) + ". Rerun the same command after the reset: finished work is kept."


class StructuredLLM:
    def __init__(
        self, conn: psycopg.Connection, stage: str, stage_cfg: dict, schema: type[T], run_id: int,
        invoke: Callable[[str, str], tuple[T, int, int]] | None = None, per_minute: int | None = None,
    ):
        self.conn, self.stage, self.cfg, self.schema, self.run_id = conn, stage, stage_cfg, schema, run_id
        self.model = stage_cfg["model"]
        self.prompt_version = stage_cfg["prompt_version"]
        self._invoke = invoke
        rate = per_minute or stage_cfg.get("per_minute", 15)
        self.limiter = _limiters.setdefault(self.model, RateLimiter(rate))
        self.calls = self.cached = 0

    def key(self, system: str, user: str) -> str:
        return cache_key(self.stage, self.model, self.prompt_version, system, user)

    def __call__(self, system: str, user: str) -> tuple[T, str, bool]:
        """Returns (answer, cache_key, came_from_cache)."""
        key = self.key(system, user)
        saved = runs.cached_answer(self.conn, key)
        if saved is not None:
            self.cached += 1
            runs.add_usage(self.conn, self.run_id, cached_calls=1)
            return self.schema.model_validate(saved), key, True
        if self._invoke is None:
            self._invoke = _default_invoke(self.cfg, self.schema)
        answer, tokens_in, tokens_out = self._call_with_retry(system, user)
        runs.save_answer(
            self.conn, key, self.stage, hashlib.sha256(user.encode("utf-8")).hexdigest()[:32],
            self.model, self.prompt_version, answer.model_dump(mode="json"), tokens_in, tokens_out,
            self.run_id,
        )
        runs.add_usage(self.conn, self.run_id, tokens_in, tokens_out, llm_calls=1)
        runs.count_usage(self.conn, "llm", 1)
        self.conn.commit()
        self.calls += 1
        return answer, key, False

    def _call_with_retry(self, system: str, user: str, attempts: int = 4):
        delay = 20
        for attempt in range(attempts):
            self.limiter.acquire()
            try:
                return self._invoke(system, user)
            except Exception as e:  # noqa: BLE001
                text = str(e)
                daily = _daily_quota_message(text)
                if daily:
                    raise DailyQuotaExhausted(daily) from e
                transient = any(s in text for s in ("429", "RESOURCE_EXHAUSTED", "503", "500",
                                                    "UNAVAILABLE", "DEADLINE", "timed out"))
                if attempt == attempts - 1 or not (transient or isinstance(e, ValueError)):
                    raise
                log.warning("%s call failed (%s); retrying in %ss", self.stage, text[:200], delay)
                time.sleep(delay)
                delay *= 2
        raise RuntimeError("unreachable")
