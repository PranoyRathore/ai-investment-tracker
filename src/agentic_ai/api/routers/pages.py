"""One route per page. Each renders its template; the page's JavaScript fetches its data."""

from pathlib import Path

from fastapi import APIRouter, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

from agentic_ai.config import ROOT

router = APIRouter(include_in_schema=False)
templates = Jinja2Templates(directory=str(ROOT / "frontend" / "templates"))


def _page(request: Request, template: str, active: str, **context) -> HTMLResponse:
    return templates.TemplateResponse(request, template, {"active": active, **context})


@router.get("/", response_class=HTMLResponse)
def overview_page(request: Request):
    return _page(request, "overview.html", "overview")


@router.get("/company/{ticker}", response_class=HTMLResponse)
def company_page(request: Request, ticker: str):
    return _page(request, "company.html", "overview", ticker=ticker.upper())


@router.get("/initiative/{initiative_id}", response_class=HTMLResponse)
def initiative_page(request: Request, initiative_id: int):
    return _page(request, "initiative.html", "overview", initiative_id=initiative_id)


@router.get("/kpis", response_class=HTMLResponse)
def kpis_page(request: Request):
    return _page(request, "kpis.html", "kpis")


@router.get("/search", response_class=HTMLResponse)
def search_page(request: Request):
    return _page(request, "search.html", "search")


@router.get("/review", response_class=HTMLResponse)
def review_page(request: Request):
    return _page(request, "review.html", "review")


@router.get("/document/{document_id}", response_class=HTMLResponse)
def document_page(request: Request, document_id: int):
    return _page(request, "document.html", "", document_id=document_id)

