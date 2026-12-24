"""Production memory and service history.

Records observations (cue advances, vision events, identity matches, ...)
tagged by calendar date, embeds them with `TextEmbedder` (see
app.memory.embeddings -- tries Voyage AI, then a local nomic-embed-text-v1.5
model, then a hashed fallback), and supports similarity search across past
services. Storage is Postgres via the existing SQLAlchemy session/engine
(see app.database).
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import text as sql_text

from app.config import settings
from app.database.connection import get_session
from app.database.repositories import MemoryRepository
from app.logging_config import get_logger

from .capability import SEARCH, STORE, MemoryCapability, memory_capability
from .embeddings import text_embedder
from .retrieval import HOUSE_STYLE_CATEGORIES, is_hashed_space, observation_matches_state
from .retrieval import summarize_house_style as _summarize_rows

logger = get_logger(__name__)

# Structured fields accepted by record_observation and stored as JSONB metadata.
STRUCTURED_FIELDS = ("service_state", "speaker_role", "category", "camera_role",
                     "atem_input", "easyworship_item", "outcome")


class MemoryManager:
    """Orchestrates recording and retrieval of production memory.

    Every method that touches the database goes through ``capability``: when
    the server is down or the schema lacks what the call needs, the call
    returns its "nothing" value at once instead of running a statement that
    is known to fail. A write that did not happen returns None and is counted
    in ``dropped_writes``; it is not kept for later.
    """

    def __init__(self, capability: MemoryCapability | None = None) -> None:
        self.capability = capability or memory_capability
        self.dropped_writes = 0
        self.skipped_cold_searches = 0

    # -- status ---------------------------------------------------------------
    def retrieval_status(self) -> dict:
        """Read the database's state now (catalog queries only) and report
        it with the embedder's. ``ready`` means similarity search works and
        its indexes are in place."""
        from app.database.memory_vectors import INDEXED_DIMENSIONS

        self.capability.refresh()
        capability = self.capability.status()
        schema = capability.get("schema") or {}
        status = {
            "backend": "pgvector",
            "embedding_provider": settings.embedding_provider,
            "ready": self.capability.ready,
            "state": capability["state"],
            "detail": capability["detail"],
            "blocker": capability["blocker"],
            "can_store": capability["can_store"],
            "can_search": capability["can_search"],
            "indexed_dimensions": list(INDEXED_DIMENSIONS),
            "pgvector_version": schema.get("pgvector_installed"),
            "pgvector_available": schema.get("pgvector_available"),
            "server_version": schema.get("server_version"),
            "schema_versions": schema.get("schema_versions", []),
            "missing_columns": schema.get("missing_columns", []),
            "missing_indexes": schema.get("missing_indexes", []),
            "spaces": self._spaces() if capability["can_store"] else [],
            "embedder": text_embedder.status(),
            "dropped_writes": self.dropped_writes,
            "skipped_cold_searches": self.skipped_cold_searches,
            "turned_away": capability["turned_away"],
            "next_check_seconds": capability["next_check_seconds"],
        }
        if not self.capability.ready:
            status["error"] = capability["detail"]
        return status

    def _spaces(self) -> list[dict]:
        """Rows per embedding space and dimension: what could be searched,
        and what is unlabelled legacy data."""
        def read():
            with get_session() as session:
                rows = session.execute(sql_text(
                    "SELECT embedding_space, cardinality(embedding) AS dimensions, count(*) AS records "
                    "FROM memory_service_observations GROUP BY 1, 2 ORDER BY 1, 2"
                )).mappings().all()
                return [dict(row) for row in rows]

        return self._database(STORE, read, [])

    # -- the guard ------------------------------------------------------------
    def _database(self, need: str, operation, nothing):
        """Run ``operation`` if the gate allows that kind of work; on failure
        close the gate and return ``nothing``."""
        if not self.capability.allows(need):
            return nothing
        try:
            result = operation()
        except Exception as error:  # noqa: BLE001 - reported once, by the capability
            self.capability.note_failure(error, need)
            return nothing
        self.capability.note_success()
        return result

    @staticmethod
    def _embed(text: str, input_type: str):
        """The embedding, or None when it could not be made. Kept apart from
        the database guard: a bad embedding is not a database outage."""
        try:
            return text_embedder.embed_with_metadata(text, input_type=input_type)
        except Exception as error:  # noqa: BLE001
            logger.warning("Embedding unavailable", error=type(error).__name__)
            return None

    # -- writes ---------------------------------------------------------------
    def record_observation(
        self,
        category: str,
        text: str,
        source: str = "system",
        occurred_at: datetime | None = None,
        service_date: str | None = None,
        *,
        service_state: str | None = None,
        speaker_role: str | None = None,
        camera_role: str | None = None,
        atem_input: int | None = None,
        easyworship_item: str | None = None,
        outcome: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Record one moment. The keyword fields are optional structured context
        stored as JSONB so the director can filter retrieval by state/role
        instead of relying on free-text similarity alone.

        Returns the stored observation, or None when it was not stored."""
        occurred_at = occurred_at or datetime.utcnow()
        service_date = service_date or occurred_at.date().isoformat()
        structured = build_metadata(
            service_state=service_state, speaker_role=speaker_role, category=category,
            camera_role=camera_role, atem_input=atem_input, easyworship_item=easyworship_item,
            outcome=outcome, extra=metadata,
        )

        def write():
            # Checked before embedding: no model call for a write that cannot land.
            embedded = self._embed(text, "document")
            if embedded is None:
                return None
            with get_session() as session:
                observation = MemoryRepository(session).add_observation(
                    service_date=service_date,
                    category=category,
                    text=text,
                    embedding=embedded.vector.tolist(),
                    embedding_space=embedded.space,
                    source=source,
                    occurred_at=occurred_at,
                    metadata=structured,
                )
                return _observation_to_dict(observation)

        stored = self._database(STORE, write, None)
        if stored is None:
            self.dropped_writes += 1
        return stored

    # -- similarity search ----------------------------------------------------
    def retrieve_similar_moments(
        self,
        state: str | None,
        speaker_role: str | None = None,
        category: str | None = None,
        limit: int = 5,
        *,
        query: str | None = None,
    ) -> list[dict[str, Any]]:
        """Director-path retrieval: filter by service state / category (and
        speaker role when given) first, then rank by embedding similarity.

        The hashed bag-of-words tier is skipped on purpose: its neighbours are
        near-random for this use and would only add noise to the prompt. If the
        strict filter finds nothing the speaker-role filter is relaxed once.

        This runs inside the director's cycle, so it never starts loading the
        local embedding model: until that has been warmed it returns nothing.
        """
        wanted = {"service_state": state, "category": category, "speaker_role": speaker_role}
        filters = {key: str(value) for key, value in wanted.items() if value}
        text = (query or " ".join(filter(None, [state, speaker_role, category]))).strip()
        embedded = self._director_query(text)
        if embedded is None:
            return []

        def find():
            with get_session() as session:
                repository = MemoryRepository(session)
                vector = embedded.vector.tolist()
                results = repository.search(vector, limit=limit, embedding_space=embedded.space,
                                            filters=filters or None)
                if not results and "speaker_role" in filters:
                    relaxed = {k: v for k, v in filters.items() if k != "speaker_role"}
                    results = repository.search(vector, limit=limit, embedding_space=embedded.space,
                                                filters=relaxed or None)
                return [{**_observation_to_dict(o), "similarity": similarity} for o, similarity in results]

        return self._database(SEARCH, find, [])

    def director_search_blocker(self) -> str | None:
        """Why the director's retrieval has nothing to search with right now,
        or None when a search can run. Reads state only: nothing is loaded,
        checked or counted."""
        if not self.capability.is_open(SEARCH):
            return "the database is not ready for similarity search"
        if not text_embedder.ready_without_loading():
            return "the embedding model is not loaded yet"
        return None

    def _director_query(self, text: str):
        """The query embedding for the director's path, or None when there is
        nothing to search with: no text, search gated off, the local model
        not loaded yet, or only the hashed tier answering."""
        if not text or not self.capability.allows(SEARCH):
            return None
        if not text_embedder.ready_without_loading():
            self.skipped_cold_searches += 1
            return None
        embedded = self._embed(text, "query")
        if embedded is not None and is_hashed_space(embedded.space):
            logger.debug("Director memory retrieval skipped: only the hashed embedding tier is available",
                         space=embedded.space)
            return None
        return embedded

    def search(self, query: str, limit: int = 10) -> list[dict[str, Any]]:
        if not self.capability.allows(SEARCH):
            return []
        embedded = self._embed(query, "query")
        if embedded is None:
            return []

        def find():
            with get_session() as session:
                results = MemoryRepository(session).search(embedded.vector.tolist(), limit=limit, embedding_space=embedded.space)
                return [
                    {**_observation_to_dict(observation), "similarity": similarity}
                    for observation, similarity in results
                ]

        return self._database(SEARCH, find, [])

    # -- history --------------------------------------------------------------
    def summarize_house_style(self, state: str | None, easyworship_item: str | None = None,
                              limit: int = 400) -> list[str]:
        """3-6 bullet rules distilled from the operator's own behaviour in
        ``state`` (slide-advance timing, preferred shots, overrides). Cheap
        aggregation over recent rows; no LLM call. Never raises."""
        if not state:
            return []

        def read():
            with get_session() as session:
                return MemoryRepository(session).recent_observations(HOUSE_STYLE_CATEGORIES, limit=limit)

        rows = self._database(STORE, read, [])
        relevant = [row for row in rows if observation_matches_state(row, state, easyworship_item)]
        return _summarize_rows(relevant, state)

    def list_services(self, limit: int = 50) -> list[dict[str, Any]]:
        def read():
            with get_session() as session:
                return MemoryRepository(session).list_service_dates(limit=limit)

        return self._database(STORE, read, [])

    def service_summary(self, service_date: str) -> dict[str, Any]:
        def read():
            with get_session() as session:
                return MemoryRepository(session).observations_for_date(service_date)

        observations = self._database(STORE, read, [])
        by_category: dict[str, int] = {}
        for observation in observations:
            by_category[observation.category] = by_category.get(observation.category, 0) + 1

        return {
            "service_date": service_date,
            "observation_count": len(observations),
            "by_category": by_category,
            "observations": [_observation_to_dict(o) for o in observations],
        }


def build_metadata(*, service_state=None, speaker_role=None, category=None, camera_role=None,
                   atem_input=None, easyworship_item=None, outcome=None,
                   extra: dict[str, Any] | None = None) -> dict[str, Any] | None:
    """JSON-safe structured metadata; None when nothing structured was given
    (so plain free-text observations keep a NULL column)."""
    values = {
        "service_state": service_state, "speaker_role": speaker_role, "category": category,
        "camera_role": camera_role, "atem_input": atem_input, "easyworship_item": easyworship_item,
        "outcome": outcome,
    }
    structured = {k: v for k, v in values.items() if v not in (None, "")}
    if len(structured) == 1 and "category" in structured and not extra:
        return None  # category alone is already a column
    _merge_extra(structured, extra)
    if "atem_input" in structured:
        try:
            structured["atem_input"] = int(structured["atem_input"])
        except (TypeError, ValueError):
            structured.pop("atem_input")
    return structured or None


def _merge_extra(structured: dict[str, Any], extra: dict[str, Any] | None) -> None:
    """Add caller-supplied keys that are set and not already structured,
    as JSON scalars (anything else by its text)."""
    for key, value in (extra or {}).items():
        if value is None or key in structured:
            continue
        structured[str(key)] = value if isinstance(value, (str, int, float, bool)) else str(value)


def _observation_to_dict(observation: Any) -> dict[str, Any]:
    meta = getattr(observation, "meta", None)
    return {
        "id": str(observation.id),
        "occurred_at": observation.occurred_at.isoformat(),
        "service_date": observation.service_date,
        "category": observation.category,
        "source": observation.source,
        "text": observation.text,
        "embedding_space": observation.embedding_space,
        "metadata": dict(meta) if isinstance(meta, dict) else {},
    }


memory_manager = MemoryManager()
