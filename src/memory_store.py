#!/usr/bin/env python3
"""
hAIveMind - Compact Memory Store with ChromaDB + Kuzu Graph

Primary store:    ChromaDB (vector embeddings + full-text search)
Graph layer:      Kuzu optional (relationship tracking, timeline, deps)
Cache layer:      Redis (per-memory items, search results, counters)

Usage:
    store()  → create/replace a memory
    get()   → single-item ChromaDB lookup
    query() → semantic + metadata-filter search
    delete()→ soft- or hard-delete
"""

import json
import hashlib
import time
import uuid
import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

import chromadb

try:
    import redis
except ImportError:
    redis = None

try:
    import kuzu
except ImportError:
    kuzu = None

logger = logging.getLogger(__name__)

KUZU_AVAIL = kuzu is not None
COL_NAME = "haivemind_memories"
CHROMA_MAX_DIST = 2.0
REDIS_TTL_MEM = 1800
REDIS_TTL_SEC = 300


def _ts() -> str:
    return datetime.utcnow().isoformat() + "Z"


def _scalar(v: Any) -> str:
    """ChromaDB needs scalar metadata — JSON-encode dicts/lists/bools."""
    if isinstance(v, bool):
        return json.dumps(v)
    if isinstance(v, (list, dict)):
        return json.dumps(v)
    if v is None:
        return ""
    if isinstance(v, (int, float)):
        return str(v)
    return str(v)


def _parse_meta(r: Dict[str, Any]) -> Dict[str, Any]:
    """Reverse _scalar — parse JSON back to native types."""
    out: Dict[str, Any] = {}
    for k, v in r.items():
        if isinstance(v, str) and (v.startswith("[") or v.startswith("{")):
            try:
                out[k] = json.loads(v)
                continue
            except json.JSONDecodeError:
                pass
        # Try parsing booleans, nulls, and numbers
        if isinstance(v, str):
            if v.lower() == "true":
                out[k] = True
                continue
            if v.lower() == "false":
                out[k] = False
                continue
            if v.lower() == "null" or v == "":
                out[k] = None
                continue
            # Try numeric conversion
            try:
                out[k] = int(v)
                continue
            except ValueError:
                pass
            try:
                out[k] = float(v)
                continue
            except ValueError:
                pass
        out[k] = v
    return out


def _mem_from_chroma(raw_id: str, raw_doc: str, raw_meta: Dict[str, Any]) -> Dict[str, Any]:
    """Build a memory dict from ChromaDB get() result."""
    return {"id": raw_id, "content": raw_doc or "", "metadata": _parse_meta(raw_meta or {})}


class MemoryStore:
    def __init__(
        self,
        chroma_path: str = "data/chroma",
        redis_host: Optional[str] = None,
        redis_port: int = 6379,
        kuzu_db_path: Optional[str] = None,
        collection_name: str = COL_NAME,
    ):
        """ChromaDB-backed memory store with Redis cache + Kuzu graph.

        Args:
            chroma_path:     Persistent ChromaDB directory.
            redis_host:      Redis host (None = no cache).
            kuzu_db_path:    Kuzu DB file path or None for no graph.
        """
        Path(chroma_path).mkdir(parents=True, exist_ok=True)

        # ─ ChromaDB
        chromadb_client = chromadb.PersistentClient(path=chroma_path)
        try:
            chromadb_client.get_or_create_collection(collection_name)
            self._col = chromadb_client.get_collection(collection_name)
        except Exception as e:
            logger.error(f"ChromaDB init failed ({e})")
            raise

        # ─ Redis cache
        self._redis = None
        if redis_host and redis is not None:
            try:
                self._redis = redis.Redis(host=redis_host, port=redis_port, db=0, decode_responses=True)
                self._redis.ping()
            except Exception as e:
                logger.warning(f"No Redis ({e})")

        # ─ Kuzu graph (best-effort, always non-blocking)
        self._kuzi_db: Optional[Any] = None
        if kuzu is not None and kuzu_db_path:
            try:
                Path(kuzu_db_path).parent.mkdir(parents=True, exist_ok=True)
                self._kuzi_db = kuzu.Database(kuzu_db_path)
                self._init_kuzi_schema()
            except Exception as e:
                logger.warning(f"No Kuzu ({e})")

    # ── helpers ───────────────────────────────────────────────────────

    def _init_kuzi_schema(self) -> None:
        session = kuzu.Connection(self._kuzi_db)
        for sql in [
            "CREATE NODE TABLE IF NOT EXISTS Memory(id STRING PRIMARY KEY, timestamp STRING, content STRING, category STRING)",
            "CREATE REL TABLE IF NOT EXISTS ShipsBefore(FROM Memory TO Memory)",
            "CREATE REL TABLE IF NOT EXISTS DependsOn(FROM Memory TO Memory, reason STRING)",
            "CREATE REL TABLE IF NOT EXISTS RelatedTo(FROM Memory TO Memory, association_type STRING, confidence FLOAT)",
        ]:
            try:
                session.execute(sql)
            except Exception as e:
                logger.debug(f"Kuzu schema ({e})")

    # ── store_memory ──────────────────────────────────────────────────

    def store_memory(
        self,
        content: str,
        category: str = "global",
        tags: Optional[List[str]] = None,
        memory_type: str = "personal",
        project_id: Optional[str] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Create or replace a memory. Returns {"memory_id": <hex>, "status": "stored"}"""
        mid = uuid.uuid4().hex
        meta: Dict[str, Any] = {
            "category": category,
            "tags": tags or [],
            "memory_type": memory_type,
            "format_version": "v2",
            "created_at": _ts(),
            "content_hash": hashlib.sha256(content.encode()).hexdigest(),
        }
        if project_id:
            meta["project_id"] = project_id
        if metadata:
            for k, v in metadata.items():
                meta[k] = v

        scalar_meta = {k: _scalar(v) for k, v in meta.items()}

        try:
            self._col.add(documents=[content], ids=[mid], metadatas=[scalar_meta])
        except Exception as e:
            logger.error(f"store_error ({e})")
            return {"error": str(e)}

        # Redis cache
        if self._redis and meta.get("tags"):
            self._redis.setex(
                f"haive:mem:{mid}", REDIS_TTL_MEM,
                json.dumps({"id": mid, "content": content, "metadata": meta}),
            )

        # Kuzu graph side-effect
        if kuzu is not None and self._kuzi_db:
            try:
                session = kuzu.Connection(self._kuzi_db)
                short = (content[:200] or "").replace('\n', ' ')
                session.execute(
                    "MERGE (m:Memory {id: $id}) SET m.timestamp=$ts, m.content=$c, m.category=$cat",
                    params={"id": mid, "ts": _ts(), "c": short, "cat": category},
                )
            except Exception as e:
                logger.debug(f"Kuzu ({e})")

        # Stats counter
        if self._redis:
            self._redis.incr("haive:stats:total_memories")

        return {"memory_id": mid, "status": "stored"}

    # ── retrieve_memory ───────────────────────────────────────────────

    def retrieve_memory(self, memory_id: str) -> Optional[Dict[str, Any]]:
        """Single-item lookup. Redis → ChromaDB."""
        if self._redis:
            raw = self._redis.get(f"haive:mem:{memory_id}")
            if raw:
                return json.loads(raw)

        try:
            result = self._col.get(ids=[memory_id], include=["metadatas", "documents"])
        except Exception as e:
            logger.warning(f"retrieve_error ({e})")
            return None

        if not result["ids"]:
            return None

        raw_meta = (result["metadatas"] or [{}])[0]
        return _mem_from_chroma(memory_id, (result["documents"] or [""])[0], raw_meta)

    # ── search_memories ───────────────────────────────────────────────

    def search_memories(
        self,
        query_text: str,
        category: Optional[str] = None,
        tags: Optional[List[str]] = None,
        date_from: Optional[str] = None,
        date_to: Optional[str] = None,
        limit: int = 20,
        confidence_threshold: float = 0.6,
    ) -> Dict[str, Any]:
        """Semantic + metadata-filter search."""
        t0 = time.time()

        # Build ChromaDB where filter
        where_clause = {}
        if category:
            where_clause["category"] = {"$eq": category}

        # Cache key
        qs = json.dumps({"q": query_text}, sort_keys=True, ensure_ascii=False)
        qhash = hashlib.md5(qs.encode()).hexdigest()

        # Check cache
        if self._redis:
            cached = self._redis.get(f"haive:search:{qhash}")
            if cached:
                resp = json.loads(cached)
                resp["cache"] = "hit"
                return resp

        # ChromaDB query
        fetch_limit = max(limit * 3, 50)
        try:
            results = self._col.query(
                query_texts=[query_text], n_results=fetch_limit,
                where=where_clause or None,
                include=["metadatas", "documents", "distances"],
            )
        except Exception as e:
            logger.error(f"search_error ({e})")
            return {"memories": [], "total_count": 0, "query": query_text, "elapsed_ms": round((time.time()-t0)*1000, 1)}

        # Post-filter by similarity
        memories = []
        for idx in range(len(results["ids"])):
            # Handle both list and nested list distance formats
            distances = results.get("distances")
            if distances:
                dist_val = distances[idx] if isinstance(distances[idx], (int, float)) else (distances[idx][0] if distances[idx] else CHROMA_MAX_DIST)
            else:
                dist_val = CHROMA_MAX_DIST
            sim = max(0.0, 1.0 - (dist_val / CHROMA_MAX_DIST))

            if sim < confidence_threshold:
                continue

            meta_raw = (results["metadatas"] or [{}])[idx]
            memories.append(_mem_from_chroma(results["ids"][idx], (results["documents"] or [""])[idx], meta_raw) | {"similarity": round(sim, 3)})

        resp = {
            "memories": memories[:limit],
            "total_count": len(memories),
            "query": query_text,
            "elapsed_ms": round((time.time()-t0)*1000, 1),
        }

        # Cache results
        if self._redis:
            self._redis.setex(f"haive:search:{qhash}", REDIS_TTL_SEC, json.dumps(resp))

        return resp

    # ── update_memory ─────────────────────────────────────────────────

    def update_memory(
        self,
        memory_id: str,
        content: Optional[str] = None,
        category: Optional[str] = None,
        tags: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        """In-place update via full-replace (ChromaDB limitation)."""
        current = self.retrieve_memory(memory_id)
        if not current:
            return {"error": "not_found"}

        # Invalidate Redis cache for this memory
        if self._redis:
            self._redis.delete(f"haive:mem:{memory_id}")

        n_content  = content       if content is not None else current.get("content", "")
        n_category = category      if category is not None else current["metadata"].get("category", "global")
        n_tags      = tags         if tags is not None     else current["metadata"].get("tags", [])

        extra_meta: Dict[str, Any] = dict(current["metadata"])
        extra_meta["format_version"] = "v2"

        return self.store_memory(content=n_content, category=n_category, tags=n_tags, metadata=extra_meta)

    # ── delete_memory ───────────────────────────────────────────────────

    def delete_memory(self, memory_id: str, hard_delete: bool = False) -> Dict[str, Any]:
        """Default soft-delete (recovery-window); hard_delete=True for Nuke."""
        current = self.retrieve_memory(memory_id)
        if not current:
            return {"error": "not_found"}

        # Invalidate Redis cache for this memory
        if self._redis:
            self._redis.delete(f"haive:mem:{memory_id}")

        # Soft: merge deleted marker into existing metadata via store()
        merged: Dict[str, Any] = dict(current.get("metadata", {}))
        merged["status"]                 = "deleted"
        merged["soft_deleted_at"]       = _ts()
        self.store_memory(
            content=current["content"], category=merged.get("category", "global"),
            tags=merged.get("tags"), metadata=merged,
        )

        if hard_delete:
            # Nuke from ChromaDB + Redis + Kuzu graph.
            try:
                self._col.delete(where={"id": memory_id})
            except Exception as e:
                logger.error(f"Delete_Chroma_error ({e})")

            if kuzu is not None and self._kuzi_db:
                try:
                    session = kuzu.Connection(self._kuzi_db)
                    session.execute("MATCH (m:Memory {id: $id}) DETACH DELETE m", params={"id": memory_id})
                except Exception as e:
                    logger.debug(f"Delete_Kuzu_error ({e})")

            return {"status": "hard_deleted"}

        return {"status": "soft_deleted"}

    # ── get_recent_memories ─────────────────────────────────────────────

    def get_recent_memories(self, hours: int = 24, category: Optional[str] = None, limit: int = 50) -> Dict[str, Any]:
        """Chronological slice from past N hours (no vector search)."""
        cutoff_dt = datetime.utcnow() - timedelta(hours=hours)
        cutoff_iso = cutoff_dt.isoformat() + "Z"

        where_clause: Dict[str, Any] = {"created_at": {"$gte": cutoff_iso}}
        if category:
            where_clause["category"] = {"$eq": category}

        try:
            results = self._col.get(where=where_clause, include=["metadatas", "documents"], limit=limit)
        except Exception as e:
            logger.warning(f"recent_error ({e})")
            return {"memories": [], "total_count": 0}

        ids_raw     = results["ids"] or []
        docs_raw     = results["documents"] or []
        metas_raw    = results["metadatas"]  or []
        mems = [_mem_from_chroma(a, b, c) for a, b, c in zip(ids_raw, docs_raw, metas_raw)]

        return {"memories": mems[:limit], "total_count": len(mems), "since_hours": hours}

    # ── get_stats ───────────────────────────────────────────────────────

    def get_stats(self) -> Dict[str, Any]:
        """Lightweight stats from Redis; no ChromaDB hit needed."""
        stats: Dict[str, Any] = {}
        if self._redis:
            val = self._redis.get("haive:stats:total_memories")
            if val is not None:
                stats["total_memories"] = int(val)
        return stats
