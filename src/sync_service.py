#!/usr/bin/env python3
"""
Memory Sync Service - REST API and WebSocket service for remote memory synchronization
Enables sharing Claude memory across multiple machines via Tailscale network
"""

import asyncio
import json
import logging
import os
import socket
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Set

import redis
import uvicorn
from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect, Depends, Security
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import httpx
import chromadb
from chromadb.config import Settings

# Import offline sync queue components for P2P event exchange
from offline_sync_queue import (
    OfflineSyncQueue,
    SyncEvent as _OfflineSyncEvent,
    sanitize_metadata,
    utc_now_iso,
)

# Import rules sync components (disabled for basic operation)
RulesSyncService = None
create_rules_sync_router = None

# Setup logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# Confidentiality levels that should NOT be synced (local-only data)
# These contain PII or confidential information that should not leave the local machine
CONFIDENTIALITY_LEVELS_NO_SYNC = ['confidential', 'pii']

# Pydantic models
class MemoryCreate(BaseModel):
    content: str
    category: str = "general"
    context: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    tags: Optional[List[str]] = None
    user_id: str = "default"

class MemoryUpdate(BaseModel):
    content: Optional[str] = None
    category: Optional[str] = None
    context: Optional[str] = None
    metadata: Optional[Dict[str, Any]] = None
    tags: Optional[List[str]] = None

# ────────────── Event-based sync models (P2P) ──────────────

class SyncEventModel(BaseModel):
    """Single memory-sync event for P2P exchange."""

    event_id: str
    memory_id: str
    operation: Literal["upsert", "update", "delete", "soft_delete", "recover"]
    category: str
    content: Optional[str] = None
    metadata: Dict[str, Any] = {}
    origin_machine: str
    origin_sequence: int
    vector_clock: Dict[str, int] = {}
    created_at: str
    updated_at: str
    sync_enabled: bool = True
    confidentiality_level: str = "normal"

class EventSyncRequest(BaseModel):
    """Batch of events to sync with a peer."""

    machine_id: str
    events: List[SyncEventModel]
    vector_clock: Dict[str, int] = {}
    since: Optional[str] = None

class EventSyncResponse(BaseModel):
    """Response from event sync endpoint."""

    status: str = "success"
    machine_id: str
    accepted_event_ids: List[str] = []
    duplicate_event_ids: List[str] = []
    rejected_event_ids: List[str] = []
    events: List[SyncEventModel] = []
    vector_clock: Dict[str, int] = {}
    queue_status: Dict[str, Any] = {}
    compatibility_mode: bool = False

class SyncRequest(BaseModel):
    """Legacy full-snapshot sync request (kept for backward compat)."""

    machine_id: str
    memories: List[Dict[str, Any]]
    vector_clock: Dict[str, int]

CONFLICT_RESOLUTION = "timestamp"

class ConnectionManager:
    """Manages WebSocket connections for real-time sync"""
    
    def __init__(self):
        self.active_connections: Dict[str, WebSocket] = {}
        self.machine_subscriptions: Dict[str, Set[str]] = {}
    
    async def connect(self, websocket: WebSocket, machine_id: str):
        await websocket.accept()
        self.active_connections[machine_id] = websocket
        logger.info(f"Machine {machine_id} connected via WebSocket")
    
    def disconnect(self, machine_id: str):
        if machine_id in self.active_connections:
            del self.active_connections[machine_id]
        if machine_id in self.machine_subscriptions:
            del self.machine_subscriptions[machine_id]
        logger.info(f"Machine {machine_id} disconnected")
    
    async def send_personal_message(self, message: str, machine_id: str):
        if machine_id in self.active_connections:
            try:
                await self.active_connections[machine_id].send_text(message)
            except Exception as e:
                logger.error(f"Failed to send message to {machine_id}: {e}")
                self.disconnect(machine_id)
    
    async def broadcast_sync_event(self, event_data: Dict[str, Any], exclude_machine: Optional[str] = None):
        """Broadcast sync events to all connected machines"""
        message = json.dumps({
            "type": "sync_event",
            "data": event_data,
            "timestamp": datetime.now().isoformat()
        })
        
        disconnected = []
        for machine_id, connection in self.active_connections.items():
            if machine_id != exclude_machine:
                try:
                    await connection.send_text(message)
                except Exception as e:
                    logger.error(f"Failed to broadcast to {machine_id}: {e}")
                    disconnected.append(machine_id)
        
        # Clean up disconnected machines
        for machine_id in disconnected:
            self.disconnect(machine_id)

# ────────────── Offline-first P2P sync service ──────────────

def _resolve_config_path() -> str:
    """Resolve config file path: env var > local config/config.json > generic fallback."""
    if os.environ.get("HAIVEMIND_CONFIG"):
        return os.environ["HAIVEMIND_CONFIG"]
    # Check current working directory first
    local_config = Path("config/config.json")
    if local_config.exists():
        return str(local_config)
    # Legacy default
    fallback = "/home/generic/haivemind-mcp-server/config/config.json"
    if Path(fallback).exists():
        return fallback
    # Try project root relative path
    alt = "/home/yari/Dev/haivemind/config/config.json"
    if Path(alt).exists():
        return alt
    raise FileNotFoundError(
        "No config file found. Set HAIVEMIND_CONFIG or place config/config.json in CWD."
    )


class MemorySyncService:
    """P2P memory sync service with offline-first SQLite event queue."""

    def __init__(self, config: Dict[str, Any]):
        self.config = config
        self.machine_id = self._get_machine_id()
        self.redis_client = None
        self.known_machines: Set[str] = set()
        self.vector_clock: Dict[str, int] = {self.machine_id: 0}
        
        # Initialize offline sync queue (local-first, durable)
        self.offline_queue = None
        try:
            oc = config.get("sync", {}).get("offline_cache", {})
            if oc.get("enabled", True):
                db_path = oc.get("path", "data/offline_sync_queue.db")
                self.offline_queue = OfflineSyncQueue(db_path, self.machine_id)
                self.offline_queue.initialize()
                logger.info("Offline sync queue initialized at %s", db_path)
        except Exception as e:
            logger.warning("Offline sync queue init failed: %s", e)
        
        # Initialize Redis
        self._init_redis()
        
        # Discover other machines via Tailscale
        if config.get('sync', {}).get('discovery', {}).get('tailscale_enabled'):
            asyncio.create_task(self._discover_machines())
    
    def _get_machine_id(self) -> str:
        """Get unique machine identifier"""
        try:
            # Try to get Tailscale hostname first
            result = subprocess.run(['tailscale', 'status', '--json'], 
                                  capture_output=True, text=True, timeout=5)
            if result.returncode == 0:
                status = json.loads(result.stdout)
                return status.get('Self', {}).get('HostName', socket.gethostname())
        except (subprocess.TimeoutExpired, FileNotFoundError, json.JSONDecodeError):
            pass
        
        return socket.gethostname()
    
    def _init_redis(self):
        """Initialize Redis connection for caching and pub/sub"""
        try:
            redis_config = self.config['storage']['redis']
            self.redis_client = redis.Redis(
                host=redis_config['host'],
                port=redis_config['port'],
                db=redis_config['db'],
                password=redis_config.get('password'),
                decode_responses=True
            )
            self.redis_client.ping()
            logger.info("Redis connection established for sync service")
        except Exception as e:
            logger.warning(f"Failed to connect to Redis: {e}")
            self.redis_client = None
    
    async def _discover_machines(self):
        """Discover other machines running memory sync via Tailscale"""
        while True:
            try:
                result = subprocess.run(['tailscale', 'status', '--json'], 
                                      capture_output=True, text=True, timeout=10)
                if result.returncode == 0:
                    status = json.loads(result.stdout)
                    for peer_key, peer_info in status.get('Peer', {}).items():
                        hostname = peer_info.get('HostName', '')
                        if hostname and hostname != self.machine_id:
                            self.known_machines.add(hostname)
                
                logger.info(f"Discovered machines: {list(self.known_machines)}")
                
            except Exception as e:
                logger.error(f"Failed to discover machines: {e}")
            
            await asyncio.sleep(300)  # Check every 5 minutes
    
    async def run_periodic_sync(self) -> None:
        """Background task: periodically sync with known peers.

        Skips peers whose backoff has not expired. Never raises out of the loop.
        """
        sync_interval = self.config.get("sync", {}).get("sync_interval", 30)
        while True:
            try:
                if not self.offline_queue or not self.known_machines:
                    await asyncio.sleep(sync_interval)
                    continue
                
                oc = self.config.get("sync", {}).get("offline_cache", {})
                max_backoff = oc.get("max_backoff_seconds", 900)
                
                for peer in list(self.known_machines):
                    # Check if backoff is active
                    try:
                        with self.offline_queue._connect() as con:
                            row = con.execute(
                                "SELECT backoff_until FROM peer_checkpoints WHERE peer_id=?",
                                (peer,),
                            ).fetchone()
                        if row and row["backoff_until"]:
                            backoff_ts = datetime.fromisoformat(row["backoff_until"])
                            if datetime.now(timezone.utc) < backoff_ts:
                                continue  # Still in backoff
                    except Exception:
                        pass  # No checkpoint or read error — proceed
                    
                    await self.sync_events_with_machine(peer)
                
            except Exception as e:
                logger.error("Periodic sync loop error: %s", e)
            
            await asyncio.sleep(sync_interval)  # configurable interval
    
    async def sync_events_with_machine(self, target_machine: str, port: int = 8899) -> bool:
        """Send queued sync events to a peer and receive their events.

        Uses the offline queue for bounded batches. On success, marks accepted
        and duplicate events as acked for that peer.
        """
        if not self.offline_queue:
            return False
        
        oc = self.config.get("sync", {}).get("offline_cache", {})
        batch_size = oc.get("batch_size", 250)

        # Pull pending events for this peer from the queue
        _sync_events: List[Any] = []
        try:
            if not self.offline_queue:
                return False
            _sync_events = self.offline_queue.get_events_for_peer(target_machine, limit=batch_size)
            if not _sync_events:
                return False

            # POST to peer's /api/sync/events endpoint
            token = self.config.get("sync", {}).get("token", "your-api-token")
            url = f"http://{target_machine}:{port}/api/sync/events"
            event_models = [SyncEventModel(**evt.to_serializable()) for evt in _sync_events]

            async with httpx.AsyncClient(timeout=30.0) as client:
                payload = EventSyncRequest(
                    machine_id=self.machine_id,
                    events=event_models,
                    vector_clock=dict(self.vector_clock),
                )
                response = await client.post(
                    url,
                    json=payload.model_dump(mode="json"),
                    headers={"Authorization": f"Bearer {token}"},
                )

            if response.status_code == 200:
                resp = EventSyncResponse(**response.json())

                # Mark accepted + duplicate events as acked for this peer
                all_done = set(resp.accepted_event_ids) | set(resp.duplicate_event_ids)
                if all_done:
                    self.offline_queue.mark_peer_acked(target_machine, all_done)

                # Apply any returned events (pull from peer)
                for remote_evt in resp.events:
                    await self._apply_remote_event(remote_evt)

                # Update vector clock from peer response
                for machine, ts in resp.vector_clock.items():
                    self.vector_clock[machine] = max(self.vector_clock.get(machine, 0), ts)

                # Update checkpoint
                self._update_peer_checkpoint(target_machine, success=True, event_count=len(resp.events))

                logger.info("Synced %d events with %s (accepted=%d dup=%d pull=%d)",
                            len(_sync_events), target_machine, len(resp.accepted_event_ids),
                            len(resp.duplicate_event_ids), len(resp.events))
                return True
            else:
                error_msg = response.text[:300]
                self._mark_peer_failed_batch(target_machine, [e.event_id for e in _sync_events], error_msg)
                logger.warning("Peer %s returned %d: %s", target_machine, response.status_code, error_msg)
                return False

        except Exception as e:
            self._mark_peer_failed_batch(target_machine, [e.event_id for e in _sync_events], str(e))
            logger.error("Failed to sync with %s: %s", target_machine, e)
            return False

    async def _apply_remote_event(self, event: SyncEventModel) -> Literal["accepted", "duplicate", "rejected"]:
        """Apply a remote event to local ChromaDB if it hasn't been seen.

        Returns the outcome: accepted, duplicate, or rejected.
        """
        # Reject confidential/pii events regardless of what the sender claims
        if event.confidentiality_level in CONFIDENTIALITY_LEVELS_NO_SYNC:
            logger.debug("Rejected remote event %s: confidentiality=%s",
                         event.event_id, event.confidentiality_level)
            return "rejected"

        # Reject if peer says it's not sync-enabled
        if not event.sync_enabled:
            return "rejected"

        # Insert into local queue (idempotent — returns False for duplicates)
        remote_evt = _OfflineSyncEvent(
            event_id=event.event_id,
            memory_id=event.memory_id,
            operation=event.operation,  # type: ignore[arg-type]
            category=event.category,
            content=event.content,
            metadata=dict(event.metadata),
            origin_machine=event.origin_machine,
            origin_sequence=event.origin_sequence,
            vector_clock=dict(event.vector_clock),
            created_at=event.created_at,
            updated_at=event.updated_at,
            sync_enabled=True,  # We already filtered above
            confidentiality_level=event.confidentiality_level,
        )

        inserted = self.offline_queue.upsert_remote_event(remote_evt) if self.offline_queue else False
        if not inserted:
            # Already seen — still ensure local ChromaDB has the memory
            await self._ensure_chroma_has_memory(event)
            return "duplicate"

        # Apply to local ChromaDB based on operation type
        if event.operation in ("upsert", "update", "recover"):
            await self._upsert_memory_in_chroma(event)
        elif event.operation in ("soft_delete",):
            await self._apply_delete_in_chroma(event, soft=True)
        elif event.operation == "delete":
            allow_hard = self.config.get("sync", {}).get("allow_remote_hard_delete", False)
            await self._apply_delete_in_chroma(event, soft=not allow_hard)

        return "accepted"

    async def _ensure_chroma_has_memory(self, event: SyncEventModel) -> None:
        """If ChromaDB doesn't have this memory, do a pull from peer or skip."""
        # For now: if already in queue, we'll get it from a full sync later.
        # This is a no-op that ensures we don't break on duplicates.
        pass

    async def _upsert_memory_in_chroma(self, event: SyncEventModel) -> None:
        """Upsert a memory into the local ChromaDB collection."""
        try:
            chroma_config = self.config["storage"]["chromadb"]
            client = chromadb.PersistentClient(
                path=chroma_config["path"],
                settings=Settings(
                    anonymized_telemetry=chroma_config.get("anonymized_telemetry", False),
                    allow_reset=True,
                ),
            )

            collection_name = f"{event.category}_memories"
            try:
                collection = client.get_collection(collection_name)
            except ValueError:
                # Collection doesn't exist yet — create it
                collection = client.create_collection(
                    name=collection_name,
                    metadata={"category": event.category, "source": "p2p-sync"},
                )

            clean_meta = sanitize_metadata(dict(event.metadata))
            # Add sync provenance metadata
            clean_meta["synced_from_machine"] = event.origin_machine
            clean_meta["last_synced_at"] = utc_now_iso()
            clean_meta["sync_event_id"] = event.event_id

            try:
                existing = collection.get(ids=[event.memory_id])
                if existing["documents"]:
                    # Memory exists — compare (updated_at, event_id) lexicographically
                    existing_meta = existing["metadatas"][0] if existing.get("metadatas") else {}
                    remote_updated = clean_meta.get("updated_at", event.updated_at)
                    existing_updated = existing_meta.get("updated_at", "")

                    if remote_updated <= existing_updated:
                        logger.debug("Remote event %s is older, skipping ChromaDB update",
                                     event.event_id)
                        return
                    # Remote wins — update
            except Exception:
                pass  # Memory doesn't exist, will add below

            collection.add(
                documents=[event.content] if event.content else [""],
                metadatas=[clean_meta],
                ids=[event.memory_id],
            )

        except Exception as e:
            logger.error("Failed to upsert memory %s from event %s: %s",
                         event.memory_id, event.event_id, e)

    async def _apply_delete_in_chroma(self, event: SyncEventModel, soft: bool = True) -> None:
        """Apply a delete to local ChromaDB (soft by default).

        Soft deletes mark metadata with deleted_at; hard deletes remove the document.
        """
        try:
            chroma_config = self.config["storage"]["chromadb"]
            client = chromadb.PersistentClient(
                path=chroma_config["path"],
                settings=Settings(
                    anonymized_telemetry=chroma_config.get("anonymized_telemetry", False),
                    allow_reset=True,
                ),
            )

            collection_name = f"{event.category}_memories"
            try:
                collection = client.get_collection(collection_name)
            except ValueError:
                return  # No local copy to delete

            if soft:
                try:
                    existing = collection.get(ids=[event.memory_id])
                    if not existing["documents"]:
                        return
                    meta = dict(existing["metadatas"][0]) if existing.get("metadatas") else {}
                    meta["deleted_at"] = utc_now_iso()
                    meta["deleted_by"] = event.origin_machine
                    meta["sync_event_id"] = event.event_id
                    collection.update(
                        ids=[event.memory_id],
                        metadatas=[sanitize_metadata(meta)],
                    )
                except Exception as e:
                    logger.error("Failed to soft-delete memory %s: %s", event.memory_id, e)
            else:
                collection.delete(ids=[event.memory_id])

        except Exception as e:
            logger.error("Failed to apply delete for memory %s: %s", event.memory_id, e)

    async     def _update_peer_checkpoint(self, peer_id: str, success: bool, event_count: int = 0) -> None:
        """Update the peer checkpoint record."""
        if not self.offline_queue:
            return
        try:
            now = utc_now_iso()
            with self.offline_queue._connect() as con:
                if success:
                    con.execute(
                        """INSERT OR REPLACE INTO peer_checkpoints
                           (peer_id, last_success_at, last_event_count, backoff_until)
                           VALUES (?, ?, ?, NULL)""",
                        (peer_id, now, event_count),
                    )
                else:
                    con.execute(
                        """INSERT OR REPLACE INTO peer_checkpoints
                           (peer_id, last_success_at, last_event_count, backoff_until)
                           VALUES (?, ?, 0, ?)""",
                        (peer_id, now),
                    )
        except Exception as e:
            logger.warning("Failed to update checkpoint for %s: %s", peer_id, e)

    def _mark_peer_failed_batch(self, peer_id: str, event_ids: List[str], error: str) -> None:
        """Mark a batch of events as failed for a peer."""
        if not self.offline_queue:
            return
        try:
            oc = self.config.get("sync", {}).get("offline_cache", {})
            max_attempts = oc.get("max_attempts_before_backoff", 3)

            # Mark individual events as failed
            self.offline_queue.mark_peer_failed(peer_id, event_ids, error)

            # If max attempts exceeded, set backoff on checkpoint
            if event_ids:
                for eid in event_ids[:1]:  # Just check one as representative
                    with self.offline_queue._connect() as con:
                        row = con.execute(
                            "SELECT attempts FROM peer_event_state WHERE peer_id=? AND event_id=?",
                            (peer_id, eid),
                        ).fetchone()
                        if row and row["attempts"] >= max_attempts:
                            self._update_peer_checkpoint(peer_id, success=False)
        except Exception as e:
            logger.warning("Failed to mark peer %s events failed: %s", peer_id, e)

        # ── Peer checkpoint & failure helpers ───────────────────────
        
    def _update_peer_checkpoint(self, peer_id: str, success: bool, event_count: int = 0) -> None:
        """Update the peer checkpoint record."""
        if not self.offline_queue:
            return
        try:
            now = utc_now_iso()
            with self.offline_queue._connect() as con:
                if success:
                    con.execute(
                        """INSERT OR REPLACE INTO peer_checkpoints
                           (peer_id, last_success_at, last_event_count, backoff_until)
                           VALUES (?, ?, ?, NULL)""",
                        (peer_id, now, event_count),
                    )
                else:
                    con.execute(
                        """INSERT OR REPLACE INTO peer_checkpoints
                           (peer_id, last_success_at, last_event_count, backoff_until)
                           VALUES (?, NULL, 0, ?)""",
                        (peer_id, now),
                    )
        except Exception as e:
            logger.warning("Failed to update checkpoint for %s: %s", peer_id, e)

    def _mark_peer_failed_batch(self, peer_id: str, event_ids: List[str], error: str) -> None:
        """Mark a batch of events as failed for a peer."""
        if not self.offline_queue:
            return
        try:
            oc = self.config.get("sync", {}).get("offline_cache", {})
            max_attempts = oc.get("max_attempts_before_backoff", 3)

            # Mark individual events as failed
            self.offline_queue.mark_peer_failed(peer_id, event_ids, error)

            # If max attempts exceeded, set backoff on checkpoint
            if event_ids:
                for eid in event_ids[:1]:  # Just check one as representative
                    with self.offline_queue._connect() as con:
                        row = con.execute(
                            "SELECT attempts FROM peer_event_state WHERE peer_id=? AND event_id=?",
                            (peer_id, eid),
                        ).fetchone()
                        if row and row["attempts"] >= max_attempts:
                            self._update_peer_checkpoint(peer_id, success=False)
        except Exception as e:
            logger.warning("Failed to mark peer %s events failed: %s", peer_id, e)




    async def _apply_remote_event(self, event: SyncEventModel) -> Literal["accepted", "duplicate", "rejected"]:
        """Apply a remote event to local ChromaDB if it hasn't been seen."""
        # Reject confidential/pii events regardless of what the sender claims
        if event.confidentiality_level in CONFIDENTIALITY_LEVELS_NO_SYNC:
            logger.debug("Rejected remote event %s: confidentiality=%s",
                         event.event_id, event.confidentiality_level)
            return "rejected"

        # Reject if peer says it's not sync-enabled
        if not event.sync_enabled:
            return "rejected"

        # Insert into local queue (idempotent — returns False for duplicates)
        remote_evt = _OfflineSyncEvent(
            event_id=event.event_id,
            memory_id=event.memory_id,
            operation=event.operation,  # type: ignore[arg-type]
            category=event.category,
            content=event.content,
            metadata=dict(event.metadata),
            origin_machine=event.origin_machine,
            origin_sequence=event.origin_sequence,
            vector_clock=dict(event.vector_clock),
            created_at=event.created_at,
            updated_at=event.updated_at,
            sync_enabled=True,  # Already filtered above
            confidentiality_level=event.confidentiality_level,
        )

        inserted = self.offline_queue.upsert_remote_event(remote_evt) if self.offline_queue else False
        if not inserted:
            await self._ensure_chroma_has_memory(event)
            return "duplicate"

        if event.operation in ("upsert", "update", "recover"):
            await self._upsert_memory_in_chroma(event)
        elif event.operation in ("soft_delete",):
            await self._apply_delete_in_chroma(event, soft=True)
        elif event.operation == "delete":
            allow_hard = self.config.get("sync", {}).get("allow_remote_hard_delete", False)
            await self._apply_delete_in_chroma(event, soft=not allow_hard)

        return "accepted"

    async def _ensure_chroma_has_memory(self, event: SyncEventModel) -> None:
        """If ChromaDB doesn't have this memory, log and skip (idempotent)."""
        pass  # Duplicate events are handled by the queue; no-op.

    async def _upsert_memory_in_chroma(self, event: SyncEventModel) -> None:
        """Upsert a memory into the local ChromaDB collection."""
        try:
            chroma_config = self.config["storage"]["chromadb"]
            client = chromadb.PersistentClient(
                path=chroma_config["path"],
                settings=Settings(
                    anonymized_telemetry=chroma_config.get("anonymized_telemetry", False),
                    allow_reset=True,
                ),
            )

            collection_name = f"{event.category}_memories"
            try:
                collection = client.get_collection(collection_name)
            except ValueError:
                collection = client.create_collection(
                    name=collection_name,
                    metadata={"category": event.category, "source": "p2p-sync"},
                )

            clean_meta = sanitize_metadata(dict(event.metadata))
            clean_meta["synced_from_machine"] = event.origin_machine
            clean_meta["last_synced_at"] = utc_now_iso()
            clean_meta["sync_event_id"] = event.event_id

            try:
                existing = collection.get(ids=[event.memory_id])
                if existing["documents"]:
                    existing_meta = existing["metadatas"][0] if existing.get("metadatas") else {}
                    remote_updated = clean_meta.get("updated_at", event.updated_at)
                    existing_updated = existing_meta.get("updated_at", "")

                    if remote_updated <= existing_updated:
                        return  # Remote is older, skip
            except Exception:
                pass  # No existing memory — will add below

            collection.add(
                documents=[event.content] if event.content else [""],
                metadatas=[clean_meta],
                ids=[event.memory_id],
            )

        except Exception as e:
            logger.error("Failed to upsert memory %s from event %s: %s",
                         event.memory_id, event.event_id, e)

    async def _apply_delete_in_chroma(self, event: SyncEventModel, soft: bool = True) -> None:
        """Apply a delete to local ChromaDB (soft by default)."""
        try:
            chroma_config = self.config["storage"]["chromadb"]
            client = chromadb.PersistentClient(
                path=chroma_config["path"],
                settings=Settings(
                    anonymized_telemetry=chroma_config.get("anonymized_telemetry", False),
                    allow_reset=True,
                ),
            )

            collection_name = f"{event.category}_memories"
            try:
                collection = client.get_collection(collection_name)
            except ValueError:
                return  # No local copy to delete

            if soft:
                try:
                    existing = collection.get(ids=[event.memory_id])
                    if not existing["documents"]:
                        return
                    meta = dict(existing["metadatas"][0]) if existing.get("metadatas") else {}
                    meta["deleted_at"] = utc_now_iso()
                    meta["deleted_by"] = event.origin_machine
                    meta["sync_event_id"] = event.event_id
                    collection.update(
                        ids=[event.memory_id],
                        metadatas=[sanitize_metadata(meta)],
                    )
                except Exception as e:
                    logger.error("Failed to soft-delete memory %s: %s", event.memory_id, e)
            else:
                collection.delete(ids=[event.memory_id])

        except Exception as e:
            logger.error("Failed to apply delete for memory %s: %s", event.memory_id, e)
            import chromadb
            from chromadb.config import Settings
            
            # Connect to local ChromaDB
            chroma_config = self.config['storage']['chromadb']
            client = chromadb.PersistentClient(
                path=chroma_config['path'],
                settings=Settings(
                    anonymized_telemetry=chroma_config.get('anonymized_telemetry', False),
                    allow_reset=True
                )
            )
            
            memories = []
            categories = self.config['memory']['categories']
            
            # Get memories from each collection
            for category in categories:
                collection_name = f"{category}_memories"
                try:
                    collection = client.get_collection(collection_name)
                    
                    # Get all memories from this collection with timeout protection
                    results = await asyncio.wait_for(
                        asyncio.get_event_loop().run_in_executor(
                            None,
                            lambda: collection.get(
                                limit=1000,  # Adjust based on needs
                                include=['documents', 'metadatas', 'embeddings']
                            )
                        ),
                        timeout=30.0
                    )
                    
                    if results['documents']:
                        for i, doc in enumerate(results['documents']):
                            metadata = results['metadatas'][i]

                            # Filter out confidential/pii memories - these should NEVER leave local machine
                            conf_level = metadata.get('confidentiality_level', 'normal')
                            if conf_level in CONFIDENTIALITY_LEVELS_NO_SYNC:
                                logger.debug(f"Skipping memory {results['ids'][i]} from sync: confidentiality_level={conf_level}")
                                continue

                            # Also check sync_enabled flag
                            if metadata.get('sync_enabled', 'true').lower() == 'false':
                                logger.debug(f"Skipping memory {results['ids'][i]} from sync: sync_enabled=false")
                                continue

                            memory_data = {
                                'id': results['ids'][i],
                                'content': doc,
                                'category': category,
                                'metadata': metadata,
                                'embedding': results['embeddings'][i] if results.get('embeddings') else None
                            }
                            memories.append(memory_data)
                            
                except ValueError:
                    # Collection doesn't exist
                    continue
                except Exception as e:
                    logger.error(f"Failed to get memories from {collection_name}: {e}")
                    continue
            
            logger.info(f"Retrieved {len(memories)} memories for sync")
            return memories
            
        except Exception as e:
            logger.error(f"Failed to get local memories for sync: {e}")
            return []
    
    async def _process_sync_response(self, remote_data: Dict[str, Any]):
        """Process sync response from remote machine"""
        remote_memories = remote_data.get('memories', [])
        remote_vector_clock = remote_data.get('vector_clock', {})
        
        # Update vector clock
        for machine, timestamp in remote_vector_clock.items():
            self.vector_clock[machine] = max(
                self.vector_clock.get(machine, 0), 
                timestamp
            )
        
        # Process remote memories and merge into local ChromaDB
        if remote_memories:
            await self._merge_remote_memories(remote_memories)
    
    async def _merge_remote_memories(self, remote_memories: List[Dict[str, Any]]):
        """Merge remote memories into local ChromaDB collections"""
        try:
            # Import ChromaDB here to avoid circular imports
            import chromadb
            from chromadb.config import Settings
            
            # Connect to local ChromaDB
            chroma_config = self.config['storage']['chromadb']
            client = chromadb.PersistentClient(
                path=chroma_config['path'],
                settings=Settings(
                    anonymized_telemetry=chroma_config.get('anonymized_telemetry', False),
                    allow_reset=True
                )
            )
            
            # Group memories by category, filtering out confidential/pii
            memories_by_category = {}
            rejected_count = 0
            for memory in remote_memories:
                # SECURITY: Reject confidential/pii memories from remote sources
                # These should never have been sent, but we double-check here
                metadata = memory.get('metadata', {})
                conf_level = metadata.get('confidentiality_level', 'normal')
                if conf_level in CONFIDENTIALITY_LEVELS_NO_SYNC:
                    logger.warning(f"Rejecting remote memory {memory.get('id', 'unknown')}: confidentiality_level={conf_level} should not be synced")
                    rejected_count += 1
                    continue

                category = memory.get('category', 'global')
                if category not in memories_by_category:
                    memories_by_category[category] = []
                memories_by_category[category].append(memory)

            if rejected_count > 0:
                logger.info(f"Rejected {rejected_count} confidential/pii memories from remote sync")
            
            # Process each category
            for category, memories in memories_by_category.items():
                collection_name = f"{category}_memories"
                
                try:
                    # Get or create collection
                    try:
                        collection = client.get_collection(collection_name)
                    except ValueError:
                        collection = client.create_collection(
                            name=collection_name,
                            metadata={"category": category, "machine_id": self.machine_id}
                        )
                    
                    # Process memories for this category
                    documents = []
                    metadatas = []
                    ids = []
                    embeddings = []
                    
                    for memory in memories:
                        memory_id = memory['id']
                        
                        # Check if memory already exists (conflict resolution)
                        try:
                            existing = collection.get(ids=[memory_id])
                            if existing['documents']:
                                # Memory exists, check if we should update
                                existing_meta = existing['metadatas'][0]
                                remote_meta = memory['metadata']
                                
                                # Sanitize remote metadata to ensure only primitive types
                                clean_remote_meta = {}
                                for key, value in remote_meta.items():
                                    if isinstance(value, (str, int, float, bool)) or value is None:
                                        clean_remote_meta[key] = value
                                    elif isinstance(value, list):
                                        # Convert lists to comma-separated strings
                                        clean_remote_meta[key] = ', '.join(str(item) for item in value)
                                    else:
                                        # Convert other types to strings
                                        clean_remote_meta[key] = str(value)
                                
                                # Simple timestamp-based conflict resolution
                                existing_time = existing_meta.get('created_at', '')
                                remote_time = clean_remote_meta.get('created_at', '')
                                
                                if remote_time > existing_time:
                                    # Remote is newer, update with timeout protection
                                    await asyncio.wait_for(
                                        asyncio.get_event_loop().run_in_executor(
                                            None,
                                            lambda: collection.update(
                                                ids=[memory_id],
                                                documents=[memory['content']],
                                                metadatas=[clean_remote_meta]
                                            )
                                        ),
                                        timeout=20.0
                                    )
                                    logger.info(f"Updated existing memory {memory_id}")
                                continue
                                
                        except Exception:
                            # Memory doesn't exist, add it
                            pass
                        
                        # Add new memory with sanitized metadata
                        # Sanitize metadata to ensure only primitive types
                        clean_metadata = {}
                        for key, value in memory['metadata'].items():
                            if isinstance(value, (str, int, float, bool)) or value is None:
                                clean_metadata[key] = value
                            elif isinstance(value, list):
                                # Convert lists to comma-separated strings
                                clean_metadata[key] = ', '.join(str(item) for item in value)
                            else:
                                # Convert other types to strings
                                clean_metadata[key] = str(value)
                        
                        documents.append(memory['content'])
                        metadatas.append(clean_metadata)
                        ids.append(memory_id)
                        
                        # Add embedding if available
                        if memory.get('embedding'):
                            embeddings.append(memory['embedding'])
                    
                    # Batch add new memories
                    if documents:
                        add_kwargs = {
                            'documents': documents,
                            'metadatas': metadatas,
                            'ids': ids
                        }
                        
                        # Only include embeddings if we have them for all documents
                        if embeddings and len(embeddings) == len(documents):
                            add_kwargs['embeddings'] = embeddings
                        
                        # Batch add with timeout protection
                        await asyncio.wait_for(
                            asyncio.get_event_loop().run_in_executor(
                                None,
                                lambda: collection.add(**add_kwargs)
                            ),
                            timeout=30.0
                        )
                        logger.info(f"Added {len(documents)} new memories to {collection_name}")
                
                except Exception as e:
                    logger.error(f"Failed to merge memories into {collection_name}: {e}")
                    continue
            
            logger.info(f"Successfully merged {len(remote_memories)} remote memories")
            
        except Exception as e:
            logger.error(f"Failed to merge remote memories: {e}")
    
    def increment_vector_clock(self):
        """Increment vector clock for this machine"""
        self.vector_clock[self.machine_id] = int(time.time())

# FastAPI app
app = FastAPI(title="Memory Sync Service", version="1.0.0")

# CORS middleware
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # In production, restrict this
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Global variables (in production, use dependency injection)
config: Dict[str, Any] = {}
sync_service: Optional[MemorySyncService] = None
rules_sync_service: Optional[Any] = None
connection_manager = ConnectionManager()
security = HTTPBearer()

def verify_token(credentials: HTTPAuthorizationCredentials = Security(security)):
    """Simple token verification (expand for production)"""
    # In production, implement proper JWT verification
    return credentials.credentials == "your-api-token"

@app.on_event("startup")
async def startup_event():
    """Initialize service on startup."""
    global config, sync_service, rules_sync_service
    
    try:
        config_path = _resolve_config_path()
    except FileNotFoundError as e:
        logger.error(str(e))
        raise
    
    with open(config_path, 'r') as f:
        config = json.load(f)
    
    sync_service = MemorySyncService(config)
    
    # Start periodic P2P sync background task
    asyncio.create_task(sync_service.run_periodic_sync())
    
    # Initialize rules sync service if enabled (disabled for basic operation)
    # if config.get('rules', {}).get('enable_haivemind_integration', True):
    #     try:
    #         # Import memory storage (would need to be passed from main memory server)
    #         rules_sync_service = RulesSyncService(config, memory_storage=None)
    #         
    #         # Add rules sync router to the app
    #         rules_router = create_rules_sync_router(rules_sync_service)
    #         app.include_router(rules_router)
    #         
    #         logger.info("Rules Sync Service initialized and integrated")
    #     except Exception as e:
    #         logger.error(f"Failed to initialize Rules Sync Service: {e}")
    
    logger.info("Memory Sync Service started")

@app.get("/")
async def root():
    """Health check endpoint"""
    return {"status": "ok", "service": "Memory Sync Service"}

@app.get("/api/status")
async def get_status():
    """Get service status and known machines"""
    if sync_service is None:
        return {
            "machine_id": "unknown",
            "known_machines": [],
            "vector_clock": {},
            "connected_websockets": 0
        }
    return {
        "machine_id": sync_service.machine_id,
        "known_machines": list(sync_service.known_machines),
        "vector_clock": sync_service.vector_clock,
        "connected_websockets": len(connection_manager.active_connections)
    }

@app.post("/api/sync")
async def handle_sync(sync_request: SyncRequest, _: str = Depends(verify_token)):
    """Handle sync request from another machine"""
    if sync_service is None:
        raise HTTPException(status_code=500, detail="Sync service not initialized")
    
    try:
        # Process incoming sync request
        await sync_service._process_sync_response({
            "memories": sync_request.memories,
            "vector_clock": sync_request.vector_clock
        })
        
        # Get local memories to send back
        local_memories = await sync_service._get_local_memories_for_sync()
        
        # Broadcast sync event to connected WebSockets
        await connection_manager.broadcast_sync_event({
            "type": "external_sync",
            "from_machine": sync_request.machine_id,
            "memory_count": len(sync_request.memories)
        }, exclude_machine=sync_request.machine_id)
        
        return {
            "status": "success",
            "machine_id": sync_service.machine_id,
            "memories": local_memories,
            "vector_clock": sync_service.vector_clock
        }
        
    except Exception as e:
        logger.error(f"Sync error: {e}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/api/trigger-sync")
async def trigger_sync(_: str = Depends(verify_token)):
    """Manually trigger sync with all known machines"""
    if sync_service is None:
        raise HTTPException(status_code=500, detail="Sync service not initialized")
    
    results = {}
    for machine in sync_service.known_machines:
        try:
            success = await sync_service.sync_events_with_machine(machine)
            results[machine] = "success" if success else "failed"
        except Exception as e:
            results[machine] = f"error: {str(e)}"
    
    return {"sync_results": results}

# ────────────── Event sync and status endpoints ──────────────

@app.post("/api/sync/events")
async def handle_event_sync(sync_request: EventSyncRequest, _: str = Depends(verify_token)) -> EventSyncResponse:
    """Handle incoming P2P event sync from a peer."""
    if sync_service is None:
        raise HTTPException(status_code=500, detail="Sync service not initialized")
    
    accepted_ids: List[str] = []
    duplicate_ids: List[str] = []
    rejected_ids: List[str] = []
    
    for evt in sync_request.events:
        outcome = await sync_service._apply_remote_event(evt)
        if outcome == "accepted":
            accepted_ids.append(evt.event_id)
        elif outcome == "duplicate":
            duplicate_ids.append(evt.event_id)
        else:
            rejected_ids.append(evt.event_id)
    
    pull_events = sync_service.offline_queue.get_events_for_peer(sync_request.machine_id) if sync_service.offline_queue else []
    pull_models = [SyncEventModel(**e.to_serializable()) for e in pull_events]
    
    return EventSyncResponse(
        status="success",
        machine_id=sync_service.machine_id,
        accepted_event_ids=accepted_ids,
        duplicate_event_ids=duplicate_ids,
        rejected_event_ids=rejected_ids,
        events=pull_models,
        vector_clock=dict(sync_service.vector_clock),
        queue_status=sync_service.offline_queue.get_status() if sync_service.offline_queue else {},
    )


@app.get("/api/sync/status")
async def get_sync_status():
    """Return sync queue status and peer checkpoints."""
    if sync_service is None:
        raise HTTPException(status_code=500, detail="Sync service not initialized")
    
    return {
        "machine_id": sync_service.machine_id,
        "known_machines": list(sync_service.known_machines),
        "vector_clock": sync_service.vector_clock,
        "queue_status": sync_service.offline_queue.get_status() if sync_service.offline_queue else {},
        "connected_websockets": len(connection_manager.active_connections),
    }


@app.websocket("/ws/{machine_id}")
async def websocket_endpoint(websocket: WebSocket, machine_id: str):
    """WebSocket endpoint for real-time sync notifications"""
    await connection_manager.connect(websocket, machine_id)
    try:
        while True:
            # Keep connection alive and handle incoming messages
            data = await websocket.receive_text()
            message = json.loads(data)
            
            if message.get("type") == "ping":
                await websocket.send_text(json.dumps({"type": "pong"}))
            elif message.get("type") == "sync_request":
                # Handle real-time sync request
                await connection_manager.broadcast_sync_event({
                    "type": "sync_request",
                    "from_machine": machine_id
                }, exclude_machine=machine_id)
                
    except WebSocketDisconnect:
        connection_manager.disconnect(machine_id)
    except Exception as e:
        logger.error(f"WebSocket error for {machine_id}: {e}")
        connection_manager.disconnect(machine_id)

def main():
    """Run the sync service."""
    try:
        config_path = _resolve_config_path()
    except FileNotFoundError as e:
        print(str(e))
        sys.exit(1)
    
    with open(config_path, 'r') as f:
        server_config = json.load(f)
    
    # Run server
    uvicorn.run(
        "sync_service:app",
        host=server_config['server']['host'],
        port=server_config['server']['port'],
        reload=server_config['server']['debug'],
        log_level="info"
    )

if __name__ == "__main__":
    main()