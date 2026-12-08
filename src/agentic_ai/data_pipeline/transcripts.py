"""Earnings call transcripts from Alpha Vantage (EARNINGS_CALL_TRANSCRIPT)."""

import os
import re
import time
from datetime import date

from agentic_ai.data_pipeline import http

AV_URL = "https://www.alphavantage.co/query"
MIN_INTERVAL = 1.2  # seconds between requests; free keys allow about 1 per second
_last_request = 0.0


def _wait_turn() -> None:
    global _last_request
    wait = _last_request + MIN_INTERVAL - time.monotonic()
    if wait > 0:
        time.sleep(wait)
    _last_request = time.monotonic()


class RateLimited(Exception):
    """Alpha Vantage refused the request because the key's quota is used up."""


def quarter_of(day: date) -> str:
    return f"{day.year}Q{(day.month - 1) // 3 + 1}"


def quarters(since: date, until: date) -> list[str]:
    """Quarters in YYYYQn form from `since` through `until`, oldest first."""
    year, q = since.year, (since.month - 1) // 3 + 1
    end_year, end_q = until.year, (until.month - 1) // 3 + 1
    out = []
    while (year, q) <= (end_year, end_q):
        out.append(f"{year}Q{q}")
        year, q = (year + 1, 1) if q == 4 else (year, q + 1)
    return out


def fetch_transcript(symbol: str, quarter: str) -> dict | None:
    """Transcript for a fiscal quarter (e.g. '2024Q1'), or None if Alpha Vantage has none."""
    key = os.getenv("ALPHAVANTAGE_API_KEY")
    if not key:
        raise RuntimeError("ALPHAVANTAGE_API_KEY is not set in .env.")
    params = {
        "function": "EARNINGS_CALL_TRANSCRIPT",
        "symbol": symbol,
        "quarter": quarter,
        "apikey": key,
    }
    for attempt in range(2):
        _wait_turn()
        data = http.get(AV_URL, params=params).json()
        # Quota and premium messages come back as HTTP 200 with an Information/Note field.
        message = data.get("Information") or data.get("Note")
        if not message:
            break
        # The free tier also allows only ~1 request/second; that one is worth a retry.
        if attempt == 0 and "per second" in message:
            time.sleep(2)
            continue
        # The daily-limit message quotes the API key; keep it out of logs.
        raise RateLimited(message.replace(key, "***"))
    if "Error Message" in data:
        raise ValueError(data["Error Message"])
    return data if data.get("transcript") else None


def transcript_to_text(data: dict) -> str:
    header = f"{data.get('symbol', '')} {data.get('quarter', '')} earnings call transcript"
    blocks = [header.strip()]
    for part in data["transcript"]:
        speaker = part.get("speaker") or "Unknown"
        if part.get("title"):
            speaker += f" ({part['title']})"
        blocks.append(f"{speaker}: {(part.get('content') or '').strip()}")
    return "\n\n".join(blocks)


# Words too common to identify a company on their own.
NAME_STOPWORDS = {"the", "group", "inc", "health", "financial", "corp", "corporation", "company",
                  "holdings", "insurance"}


def names_company(data: dict, ticker: str, name: str, former_names: list[str] | tuple = ()) -> bool:
    """Whether the call's opening (first few speaker turns) names the company: its name, a
    distinctive word of it, a former name, or its ticker in capitals. Alpha Vantage has returned
    another company's call under a ticker (Woodside Energy's under CNC), which this catches."""
    turns = (data.get("transcript") or [])[:4]
    opening = " ".join((part.get("content") or "") for part in turns)
    lowered = opening.lower()
    words = [w.strip(".,").lower() for w in re.split(r"[\s.]+", name) if w.strip(".,")]
    keys = {name.lower()} | {w for w in words if len(w) > 2 and w not in NAME_STOPWORDS}
    keys |= {n.lower() for n in former_names}
    if any(re.search(r"\b" + re.escape(k) + r"\b", lowered) for k in keys):
        return True
    return re.search(r"\b" + re.escape(ticker.upper()) + r"\b", opening) is not None
