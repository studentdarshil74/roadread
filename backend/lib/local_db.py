import copy
import json
import logging
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

logger = logging.getLogger(__name__)

def _serialize_value(val: Any) -> Any:
    if isinstance(val, datetime):
        return {"__type__": "datetime", "val": val.isoformat()}
    if isinstance(val, dict):
        return {k: _serialize_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_serialize_value(v) for v in val]
    return val

def _deserialize_value(val: Any) -> Any:
    if isinstance(val, dict):
        if val.get("__type__") == "datetime" and "val" in val:
            try:
                return datetime.fromisoformat(val["val"])
            except Exception:
                return val["val"]
        return {k: _deserialize_value(v) for k, v in val.items()}
    if isinstance(val, list):
        return [_deserialize_value(v) for v in val]
    return val

def _matches_filter(doc: Dict[str, Any], filt: Optional[Dict[str, Any]]) -> bool:
    if not filt:
        return True
    for k, v in filt.items():
        if k == "$set":
            continue
        doc_val = doc.get(k)
        if isinstance(v, dict):
            # rudimentary support if needed
            return False
        if doc_val != v:
            return False
    return True

class LocalCursor:
    def __init__(self, items: List[Dict[str, Any]]):
        self._items = items

    def sort(self, key_or_list: Union[str, List[Tuple[str, int]]], direction: int = 1) -> "LocalCursor":
        if isinstance(key_or_list, list) and key_or_list:
            key, direction = key_or_list[0]
        else:
            key = str(key_or_list)

        def sort_key(d: Dict[str, Any]) -> Any:
            val = d.get(key)
            if val is None:
                return ""
            if isinstance(val, datetime):
                return val.timestamp()
            return str(val)

        reverse = (direction == -1 or direction == "desc" or direction == "DESCENDING")
        self._items = sorted(self._items, key=sort_key, reverse=reverse)
        return self

    async def to_list(self, length: Optional[int] = None) -> List[Dict[str, Any]]:
        items = [copy.deepcopy(item) for item in self._items]
        if length is not None:
            return items[:length]
        return items

class LocalCollection:
    def __init__(self, name: str, db: "LocalDatabase"):
        self.name = name
        self.db = db

    @property
    def _docs(self) -> List[Dict[str, Any]]:
        return self.db._store.setdefault(self.name, [])

    async def create_indexes(self, models: Any) -> List[str]:
        return []

    async def count_documents(self, filt: Optional[Dict[str, Any]] = None) -> int:
        filt = filt or {}
        return sum(1 for d in self._docs if _matches_filter(d, filt))

    async def find_one(
        self, filt: Optional[Dict[str, Any]] = None, sort: Optional[List[Tuple[str, int]]] = None
    ) -> Optional[Dict[str, Any]]:
        cursor = self.find(filt)
        if sort:
            cursor.sort(sort)
        docs = await cursor.to_list(1)
        return docs[0] if docs else None

    def find(self, filt: Optional[Dict[str, Any]] = None) -> LocalCursor:
        matched = [d for d in self._docs if _matches_filter(d, filt)]
        return LocalCursor(matched)

    async def insert_one(self, document: Dict[str, Any]) -> Any:
        doc = copy.deepcopy(document)
        doc.setdefault("_id", f"local_{len(self._docs)+1}_{os.urandom(4).hex()}")
        self._docs.append(doc)
        self.db._save()
        class InsertResult:
            inserted_id = doc["_id"]
        return InsertResult()

    async def insert_many(self, documents: List[Dict[str, Any]]) -> Any:
        for document in documents:
            doc = copy.deepcopy(document)
            doc.setdefault("_id", f"local_{len(self._docs)+1}_{os.urandom(4).hex()}")
            self._docs.append(doc)
        self.db._save()
        class InsertManyResult:
            inserted_ids = [d["_id"] for d in self._docs[-len(documents):]]
        return InsertManyResult()

    async def update_one(
        self, filt: Dict[str, Any], update: Dict[str, Any], upsert: bool = False
    ) -> Any:
        found_idx = None
        for i, d in enumerate(self._docs):
            if _matches_filter(d, filt):
                found_idx = i
                break

        if found_idx is not None:
            doc = self._docs[found_idx]
            if "$set" in update:
                for k, v in update["$set"].items():
                    doc[k] = copy.deepcopy(v)
            else:
                for k, v in update.items():
                    doc[k] = copy.deepcopy(v)
            self.db._save()
        elif upsert:
            new_doc = copy.deepcopy(filt)
            if "$set" in update:
                for k, v in update["$set"].items():
                    new_doc[k] = copy.deepcopy(v)
            else:
                for k, v in update.items():
                    new_doc[k] = copy.deepcopy(v)
            new_doc.setdefault("_id", f"local_{len(self._docs)+1}_{os.urandom(4).hex()}")
            self._docs.append(new_doc)
            self.db._save()

        class UpdateResult:
            matched_count = 1 if found_idx is not None else 0
            modified_count = 1 if found_idx is not None else 0
        return UpdateResult()

class LocalDatabase:
    def __init__(self, file_path: Path):
        self.file_path = file_path
        self._store: Dict[str, List[Dict[str, Any]]] = {}
        self._load()

    def __getitem__(self, name: str) -> LocalCollection:
        return LocalCollection(name, self)

    def __getattr__(self, name: str) -> LocalCollection:
        return LocalCollection(name, self)

    def _load(self) -> None:
        if self.file_path.exists():
            try:
                with open(self.file_path, "r", encoding="utf-8") as f:
                    raw = json.load(f)
                    self._store = _deserialize_value(raw)
                    logger.info("Loaded local database from %s", self.file_path)
            except Exception as e:
                logger.warning("Failed to load local DB %s: %s; starting fresh", self.file_path, e)
                self._store = {}

    def _save(self) -> None:
        try:
            self.file_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.file_path.with_suffix(".tmp")
            serialized = _serialize_value(self._store)
            with open(temp_path, "w", encoding="utf-8") as f:
                json.dump(serialized, f, indent=2)
            temp_path.replace(self.file_path)
        except Exception as e:
            logger.warning("Failed to save local DB to %s: %s", self.file_path, e)

class LocalClient:
    def __init__(self, db: LocalDatabase):
        self._db = db

    def __getitem__(self, name: str) -> LocalDatabase:
        return self._db

    def close(self) -> None:
        self._db._save()
