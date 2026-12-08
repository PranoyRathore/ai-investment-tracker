"""SEC EDGAR: ticker -> CIK lookup, filing lists, and filing document downloads."""

import json
import os
from datetime import date
from pathlib import Path

from bs4 import BeautifulSoup

from agentic_ai.data_pipeline import http
from agentic_ai.fileio import atomic_write_text

TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/{name}"
ARCHIVES_URL = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}"


def _headers() -> dict:
    user_agent = os.getenv("SEC_USER_AGENT")
    if not user_agent:
        raise RuntimeError(
            "SEC_USER_AGENT is not set in .env (SEC requires 'Your Name your@email.com')."
        )
    return {"User-Agent": user_agent}


def get_cik(ticker: str, cache_path: Path) -> int:
    """Look up a company's CIK from SEC's ticker list (cached after the first download)."""
    if cache_path.exists():
        data = json.loads(cache_path.read_text(encoding="utf-8"))
    else:
        data = http.get(TICKERS_URL, headers=_headers()).json()
        atomic_write_text(cache_path, json.dumps(data))
    wanted = ticker.upper().replace(".", "-")  # SEC writes class shares as BRK-B
    for entry in data.values():
        if entry["ticker"].upper() == wanted:
            return int(entry["cik_str"])
    raise ValueError(f"Ticker '{ticker}' not found in SEC's ticker list")


def _rows(columns: dict) -> list[dict]:
    """Turn EDGAR's column-oriented filing arrays into one dict per filing."""
    keys = list(columns)
    return [dict(zip(keys, values)) for values in zip(*columns.values())]


def _keep(filing: dict, forms: list[str], since: str, eight_k_items: list[str]) -> bool:
    if filing["form"] not in forms or filing["filingDate"] < since:
        return False
    if not filing.get("primaryDocument"):
        return False
    if filing["form"] == "8-K" and eight_k_items:
        filed = {item.strip() for item in (filing.get("items") or "").split(",")}
        return bool(filed & set(eight_k_items))
    return True


def list_filings(
    cik: int, forms: list[str], since: date, eight_k_items: list[str] | None = None
) -> list[dict]:
    """Filings of the given form types filed on or after `since`, oldest first.
    8-Ks are kept only if they report one of `eight_k_items` (e.g. 2.02 = earnings)."""
    data = http.get(SUBMISSIONS_URL.format(name=f"CIK{cik:010d}.json"), headers=_headers()).json()
    filings = _rows(data["filings"]["recent"])
    # Older filings live in extra pages; fetch only those that reach back into our range.
    for page in data["filings"].get("files", []):
        if page["filingTo"] >= since.isoformat():
            url = SUBMISSIONS_URL.format(name=page["name"])
            filings += _rows(http.get(url, headers=_headers()).json())
    kept = [f for f in filings if _keep(f, forms, since.isoformat(), eight_k_items or [])]
    return sorted(kept, key=lambda f: f["filingDate"])


def _exhibit_names(index_html: str, prefix: str) -> list[str]:
    """File names of exhibits whose type starts with `prefix`, from a filing's index page."""
    soup = BeautifulSoup(index_html, "html.parser")
    names = []
    for row in soup.select("table.tableFile tr"):
        cells = row.find_all("td")
        if len(cells) >= 4 and cells[3].get_text(strip=True).upper().startswith(prefix):
            link = cells[2].find("a")
            if link and link.get("href"):
                names.append(link["href"].rsplit("/", 1)[-1])
    return names


def download_document(cik: int, accession: str, name: str) -> str:
    folder = ARCHIVES_URL.format(cik=cik, accession=accession.replace("-", ""))
    return http.get(f"{folder}/{name}", headers=_headers()).text


def list_exhibits(cik: int, form: str, accession: str, exhibits: dict | None) -> list[str]:
    """File names of the exhibits to keep for this form. `exhibits` maps a form to exhibit
    types, such as {"8-K": ["EX-99"]}, and applies the same way to every company."""
    prefixes = (exhibits or {}).get(form, [])
    if not prefixes:
        return []
    index_html = download_document(cik, accession, f"{accession}-index.htm")
    return [name for prefix in prefixes for name in _exhibit_names(index_html, prefix)]


def download_filing(cik: int, filing: dict, exhibits: dict | None = None) -> list[tuple[str, str]]:
    """Download a filing's primary document and its configured exhibits, as (file name,
    content) pairs with the primary document first."""
    accession = filing["accessionNumber"]
    primary = filing["primaryDocument"]
    names = [primary, *list_exhibits(cik, filing["form"], accession, exhibits)]
    return [(name, download_document(cik, accession, name)) for name in names]
