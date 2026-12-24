"""Production memory API: search and browse past-service observations."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.dependencies import get_memory_manager

router = APIRouter(prefix="/api/memory", tags=["Memory"])


@router.get("/status")
def retrieval_status(memory_manager=Depends(get_memory_manager)):
    return memory_manager.retrieval_status()


class RecordObservationRequest(BaseModel):
    # The limits are the columns' own: a value the database would refuse is
    # refused here, as the caller's error and not as a database failure.
    category: str = Field(max_length=50)
    text: str = Field(max_length=20000)
    source: str = Field(default="manual", max_length=100)


@router.post("/observations")
def record_observation(request: RecordObservationRequest, memory_manager=Depends(get_memory_manager)):
    stored = memory_manager.record_observation(request.category, request.text, request.source)
    if stored is None:
        # Never answer 200 for something that was not written.
        raise HTTPException(status_code=503, detail="observation not stored: production memory is unavailable")
    return stored


@router.get("/search")
def search_memory(q: str, limit: int = Query(10, ge=1, le=100), memory_manager=Depends(get_memory_manager)):
    return {"results": memory_manager.search(q, limit=limit)}


@router.get("/services")
def list_services(limit: int = 50, memory_manager=Depends(get_memory_manager)):
    return {"services": memory_manager.list_services(limit=limit)}


@router.get("/services/{service_date}")
def get_service_summary(service_date: str, memory_manager=Depends(get_memory_manager)):
    return memory_manager.service_summary(service_date)
