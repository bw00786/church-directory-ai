"""Apply the pgvector memory migration and optionally re-embed unlabelled rows."""

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.database.connection import _engine, SessionLocal
from app.database.migrations import migrate
from app.database.memory_vectors import validate_embedding
from app.database.models import ServiceObservation
from app.memory.embeddings import text_embedder


def backfill(factory=SessionLocal, embedder=text_embedder, batch_size=100):
    count = 0
    while True:
        with factory() as session:
            rows = list(session.scalars(select(ServiceObservation).where(
                ServiceObservation.embedding_space.is_(None)
            ).order_by(ServiceObservation.id).limit(batch_size)))
            if not rows:
                break
            for row in rows:
                embedded = embedder.embed_with_metadata(row.text, input_type="document")
                vector = embedded.vector.tolist()
                validate_embedding(vector)
                row.embedding = vector
                row.embedding_space = embedded.space
            session.commit()
            count += len(rows)
    return count


def main(argv=None) -> int:
    """Exit code 0 when the schema is complete, 3 when the relational part
    was applied and vector search is blocked by the server (pgvector missing,
    too old or no privilege): nothing is re-embedded then."""
    from app.database.migrations import MigrationBlocked

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backfill", action="store_true", help="Re-embed unlabelled legacy rows from text; may call the configured provider")
    args = parser.parse_args(argv)
    try:
        result = {"migration": migrate(_engine)}
    except MigrationBlocked as blocked:
        print(json.dumps({"migration": "blocked", "blocker": blocked.blocker, "detail": str(blocked)}))
        return 3
    if args.backfill:
        result["backfilled"] = backfill()
    print(json.dumps(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
