"""Initiatives: status history, disclosures and target-outcome pairs."""

import psycopg
from fastapi import APIRouter, Depends, HTTPException

from agentic_ai.api import services
from agentic_ai.api.deps import get_conn
from agentic_ai.database import initiatives as idb

router = APIRouter(prefix="/api/initiatives", tags=["initiatives"])


@router.get("/{initiative_id}")
def get_initiative(initiative_id: int, conn: psycopg.Connection = Depends(get_conn)) -> dict:
    data = services.initiative(conn, initiative_id)
    if data is None:
        raise HTTPException(404, f"No initiative {initiative_id}")
    return data


@router.get("")
def list_initiatives(ticker: str, conn: psycopg.Connection = Depends(get_conn)) -> list[dict]:
    return [dict(r) for r in idb.list_for_company(conn, ticker.upper())]
