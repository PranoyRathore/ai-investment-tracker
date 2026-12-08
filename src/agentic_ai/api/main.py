"""Creates the FastAPI app and includes the routers.

    uvicorn agentic_ai.api.main:app --reload
"""

from contextlib import asynccontextmanager

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles

from agentic_ai.api.routers import companies, disclosures, ingestion, initiatives, kpis, pages, reviews, search
from agentic_ai.config import ROOT
from agentic_ai.database.connection import DatabaseNotConfigured, close_pool


@asynccontextmanager
async def lifespan(app: FastAPI):
    yield
    close_pool()


app = FastAPI(
    title="AI Investment Tracker",
    description="AI disclosures, initiatives and KPIs from SEC filings and earnings calls, "
    "each traceable to its source sentence.",
    lifespan=lifespan,
)
app.mount("/static", StaticFiles(directory=str(ROOT / "frontend" / "static")), name="static")


@app.middleware("http")
async def revalidate_static(request: Request, call_next):
    """Browsers must re-check scripts and styles on each load (a cheap 304 when unchanged), so
    an update to the app is never hidden behind a stale cached copy."""
    response = await call_next(request)
    if request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response
for module in (pages, companies, initiatives, disclosures, search, kpis, reviews, ingestion):
    app.include_router(module.router)


@app.exception_handler(DatabaseNotConfigured)
async def no_database(request: Request, exc: DatabaseNotConfigured):
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(psycopg.OperationalError)
async def database_down(request: Request, exc: psycopg.OperationalError):
    return JSONResponse(status_code=503, content={
        "detail": "The database isn't answering. Check that the postgresql-x64-18 service is running."})
