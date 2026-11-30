"""Shared Mongo handle — import `client`/`db` from here (server.py, routers, seed.py).

If MONGO_URL is provided, connects to MongoDB.
If MONGO_URL is omitted (e.g. running without a cloud database on Render),
it falls back to a persistent JSON-backed database stored in uploads/local_db.json.
"""

import logging
import os
from pathlib import Path

from dotenv import load_dotenv
from pymongo import ASCENDING, DESCENDING, IndexModel

load_dotenv(Path(__file__).parent.parent / ".env")

logger = logging.getLogger(__name__)

mongo_url = os.environ.get("MONGO_URL", "").strip()
db_name = os.environ.get("DB_NAME", "roadread")


def _init_local():
    from lib.local_db import LocalClient, LocalDatabase
    db_file = Path(__file__).parent.parent / "uploads" / "local_db.json"
    ldb = LocalDatabase(db_file)
    logger.info("Operating in standalone mode: persistent JSON store at %s", db_file)
    return LocalClient(ldb), ldb


if mongo_url:
    try:
        from motor.motor_asyncio import AsyncIOMotorClient
        client = AsyncIOMotorClient(mongo_url, serverSelectionTimeoutMS=3000)
        db = client[db_name]
        logger.info("Connected to MongoDB using MONGO_URL")
    except Exception as exc:
        logger.warning("Failed to connect to MongoDB (%s), falling back to standalone mode", exc)
        client, db = _init_local()
else:
    client, db = _init_local()


# One entry per collection: every field a route filters, sorts, or dedupes on. Applied by ensure_indexes() at startup.
INDEXES: dict[str, list[IndexModel]] = {
    "status_checks": [IndexModel([("timestamp", DESCENDING)], name="timestamp_desc")],
    "ai_road_briefs": [
        IndexModel([("id", ASCENDING)], name="id", unique=True),
        IndexModel([("project_id", ASCENDING), ("created_at", DESCENDING)], name="project_created"),
    ],
    "projects": [
        IndexModel([("id", ASCENDING)], name="id", unique=True),
        IndexModel([("updated_at", DESCENDING)], name="updated_at_desc"),
    ],
    "issues": [
        IndexModel([("id", ASCENDING)], name="id", unique=True),
        IndexModel([("project_id", ASCENDING), ("created_at", DESCENDING)], name="project_created"),
    ],
}


async def ensure_indexes() -> None:
    for collection, models in INDEXES.items():
        for model in models:
            try:
                await db[collection].create_indexes([model])
            except Exception as exc:
                logger.error("ensure_indexes(%s.%s): %s", collection, model.document["name"], exc)
