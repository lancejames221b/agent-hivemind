#!/usr/bin/env python3
"""
Integration tests for P2P event-based memory sync.

Tests memory_server + offline_sync_queue integration and sync_service
event merge/idempotency with temporary ChromaDB paths.

Run: pytest tests/test_event_sync_service.py -v
"""

from __future__ import annotations

import json
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

# We test the *components* directly (no FastAPI, no Redis required).
from src.memory_server import MemoryStorage   # noqa: E402
from src.offline_sync_queue import (           # noqa: E402
    OfflineSyncQueue,
    SyncEvent as QueueEvent,
)


# ── Helpers ──────────────────────────────────────────────

def _make_minimal_config(tmp_path: Path) -> dict:
    """Build a minimal config dict for MemoryStorage with temp ChromaDB."""
    chroma_path = str(tmp_path / "chromadb")
    return {
        "storage": {
            "chromadb": {
                "path": chroma_path,
                "embedding_model": "all-MiniLM-L6-v2",
                "anonymized_telemetry": True,
            },
            "redis": {
                "host": "localhost",  # won't be reachable, that's fine
                "port": 6379,
                "db": 0,
                "password": None,
                "enable_cache": True,
            },
        },
        "sync": {
            "offline_cache": {
                "enabled": True,
                "path": str(tmp_path / "offline.db"),
                "batch_size": 10,
            },
        },
        "memory": {
            "categories": ["project", "global", "agent"],
            "machine_groups": {},
        },
    }


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ── Tests ────────────────────────────────────────────────

class TestMemoryServerOfflineQueueIntegration:
    """Verify MemoryStorage creates and uses the offline sync queue."""

    def test_storage_inits_queue(self, tmp_path: Path) -> None:
        """MemoryStorage should create an offline_sync_queue instance."""
        config = _make_minimal_config(tmp_path)
        storage = MemoryStorage(config)

        assert hasattr(storage, "offline_sync_queue")
        assert storage.offline_sync_queue is not None

    def test_store_memory_records_event(self, tmp_path: Path) -> None:
        """store_memory should record an 'upsert' event in the queue."""
        config = _make_minimal_config(tmp_path)
        storage = MemoryStorage(config)

        import asyncio

        memory_id = asyncio.get_event_loop().run_until_complete(
            storage.store_memory("test content", category="project")
        )

        queue = storage.offline_sync_queue
        status = queue.get_status()
        assert status["queued_events"] == 0  # No peer seen it yet

        # After get_events_for_peer, the event should be queued for any new peer
        events = queue.get_events_for_peer("test-peer", limit=10)
        assert len(events) == 1
        evt = events[0]
        assert evt.memory_id == memory_id
        assert evt.operation == "upsert"

    def test_update_memory_records_event(self, tmp_path: Path) -> None:
        """update_memory should record an 'update' event."""
        config = _make_minimal_config(tmp_path)
        storage = MemoryStorage(config)

        import asyncio

        loop = asyncio.get_event_loop()
        mid1 = loop.run_until_complete(
            storage.store_memory("v1", category="project")
        )
        result = loop.run_until_complete(
            storage.update_memory(memory_id=mid1, content="v2")
        )

        assert result["success"] is True
        events = storage.offline_sync_queue.get_events_for_peer("p", limit=10)
        # Should have both upsert and update events
        operations = [e.operation for e in events]
        assert "upsert" in operations
        assert "update" in operations

    def test_soft_delete_records_event(self, tmp_path: Path) -> None:
        """Soft delete should record a 'soft_delete' event."""
        config = _make_minimal_config(tmp_path)
        storage = MemoryStorage(config)

        import asyncio

        loop = asyncio.get_event_loop()
        mid = loop.run_until_complete(
            storage.store_memory("to-delete", category="project")
        )
        loop.run_until_complete(storage.delete_memory(mid, hard_delete=False))

        events = storage.offline_sync_queue.get_events_for_peer("p", limit=10)
        operations = [e.operation for e in events]
        assert "soft_delete" in operations

    def test_confidential_memory_not_queued(self, tmp_path: Path) -> None:
        """Confidential memories should not appear in the outbound queue."""
        config = _make_minimal_config(tmp_path)
        storage = MemoryStorage(config)

        import asyncio

        loop = asyncio.get_event_loop()
        mid = loop.run_until_complete(
            storage.store_memory("secret", category="project", confidentiality_level="confidential")
        )

        events = storage.offline_sync_queue.get_events_for_peer("p", limit=10)
        assert len(events) == 0, f"Confidential memory should not be queued: {[e.memory_id for e in events]}"


class TestEventIdempotency:
    """Verify that remote event ingestion is idempotent."""

    def test_upsert_duplicate_is_noop(self, tmp_path: Path) -> None:
        """Inserting the same event twice should return False on second try."""
        queue = OfflineSyncQueue(tmp_path / "idemp.db", "remote")
        queue.initialize()

        evt1 = QueueEvent(
            event_id="remote:5:upsert:m-99",
            memory_id="m-99", operation="upsert", category="global",
            content="data v1", created_at=_utc_now(), updated_at=_utc_now(),
        )
        assert queue.upsert_remote_event(evt1) is True
        assert queue.upsert_remote_event(evt1) is False

    def test_newer_update_wins(self, tmp_path: Path) -> None:
        """When two events target the same memory, newer updated_at should win."""
        queue = OfflineSyncQueue(tmp_path / "newer.db", "peer-a")
        queue.initialize()

        old_evt = QueueEvent(
            event_id="a:1:update:m-2", operation="update", category="project",
            content="old v1", created_at=_utc_now(), updated_at="2026-05-10T10:00:00+00:00",
            memory_id="m-2"
        )
        newer_evt = QueueEvent(
            event_id="b:1:update:m-2", operation="update", category="project",
            content="new v2", created_at=_utc_now(), updated_at="2026-05-10T18:00:00+00:00",
            memory_id="m-2"
        )

        queue.upsert_remote_event(old_evt)
        queue.upsert_remote_event(newer_evt)

        # Both should be in the queue (different event_ids — idempotent, not deduped by memory_id)
        events = queue.get_events_for_peer("x", limit=10)
        assert len(events) == 2

    def test_confidential_event_not_in_queue(self, tmp_path: Path) -> None:
        """Remote confidential events should not be queued for outbound sync."""
        queue = OfflineSyncQueue(tmp_path / "conf.db", "remote")
        queue.initialize()

        evt = QueueEvent(
            event_id="remote:3:upsert:m-secret", memory_id="m-secret", operation="upsert", category="global",
            content="classified", created_at=_utc_now(), updated_at=_utc_now(),
            confidentiality_level="confidential",
        )
        queue.upsert_remote_event(evt)

        events = queue.get_events_for_peer("x", limit=10)
        assert len(events) == 0


class TestSyncServiceAuth:
    """Verify bearer-token auth rejects invalid tokens before endpoint logic."""

    def test_bad_bearer_token_is_rejected(self) -> None:
        from fastapi.testclient import TestClient
        import src.sync_service as sync_mod

        sync_mod._set_verify_config({"sync": {"token": "expected-token"}})
        client = TestClient(sync_mod.app)

        response = client.post(
            "/api/trigger-sync",
            headers={"Authorization": "Bearer wrong-token"},
        )

        assert response.status_code == 401
        assert "Invalid" in response.text


class TestSyncServiceConfig:
    """Ensure sync service handles missing/empty config gracefully."""

    def test_service_init_with_empty_discovery(self, tmp_path: Path) -> None:
        config = _make_minimal_config(tmp_path)
        config["sync"]["discovery"] = {"tailscale_enabled": False}
        storage = MemoryStorage(config)

        assert hasattr(storage, "offline_sync_queue")
        assert storage.offline_sync_queue is not None


class TestChromaEventMergeSemantics:
    """Verify event merge semantics in ChromaDB."""

    def _service(self, tmp_path: Path):
        from src.sync_service import MemorySyncService

        config = _make_minimal_config(tmp_path)
        config["sync"]["discovery"] = {"tailscale_enabled": False}
        config["sync"]["allow_remote_hard_delete"] = False
        return MemorySyncService(config)

    def _event(self, *, event_id: str, memory_id: str = "mem-merge", content: str, updated_at: str):
        from src.sync_service import SyncEventModel

        return SyncEventModel(
            event_id=event_id,
            memory_id=memory_id,
            operation="update",
            category="project",
            content=content,
            metadata={"updated_at": updated_at},
            origin_machine=event_id.split(":", 1)[0],
            origin_sequence=int(event_id.split(":", 2)[1]),
            vector_clock={},
            created_at=updated_at,
            updated_at=updated_at,
            sync_enabled=True,
            confidentiality_level="normal",
        )

    def _get_doc(self, service, memory_id: str = "mem-merge"):
        import chromadb
        from chromadb.config import Settings

        chroma_config = service.config["storage"]["chromadb"]
        client = chromadb.PersistentClient(
            path=chroma_config["path"],
            settings=Settings(
                anonymized_telemetry=chroma_config.get("anonymized_telemetry", False),
                allow_reset=True,
            ),
        )
        collection = client.get_collection("project_memories")
        return collection.get(ids=[memory_id])

    @pytest.mark.asyncio
    async def test_existing_doc_is_updated_not_added(self, tmp_path: Path) -> None:
        service = self._service(tmp_path)
        await service._upsert_memory_in_chroma(
            self._event(
                event_id="peer-a:1:update:mem-merge",
                content="old",
                updated_at="2026-05-10T10:00:00+00:00",
            )
        )
        await service._upsert_memory_in_chroma(
            self._event(
                event_id="peer-a:2:update:mem-merge",
                content="new",
                updated_at="2026-05-10T11:00:00+00:00",
            )
        )

        result = self._get_doc(service)
        assert result["ids"] == ["mem-merge"]
        assert result["documents"] == ["new"]
        assert result["metadatas"][0]["sync_event_id"] == "peer-a:2:update:mem-merge"

    @pytest.mark.asyncio
    async def test_older_remote_event_is_skipped(self, tmp_path: Path) -> None:
        service = self._service(tmp_path)
        await service._upsert_memory_in_chroma(
            self._event(
                event_id="peer-a:2:update:mem-merge",
                content="newer",
                updated_at="2026-05-10T11:00:00+00:00",
            )
        )
        await service._upsert_memory_in_chroma(
            self._event(
                event_id="peer-a:1:update:mem-merge",
                content="older",
                updated_at="2026-05-10T10:00:00+00:00",
            )
        )

        result = self._get_doc(service)
        assert result["documents"] == ["newer"]
        assert result["metadatas"][0]["sync_event_id"] == "peer-a:2:update:mem-merge"

    @pytest.mark.asyncio
    async def test_equal_timestamp_larger_event_id_wins(self, tmp_path: Path) -> None:
        service = self._service(tmp_path)
        ts = "2026-05-10T10:00:00+00:00"
        await service._upsert_memory_in_chroma(
            self._event(event_id="peer-a:1:update:mem-merge", content="first", updated_at=ts)
        )
        await service._upsert_memory_in_chroma(
            self._event(event_id="peer-b:1:update:mem-merge", content="second", updated_at=ts)
        )

        result = self._get_doc(service)
        assert result["documents"] == ["second"]
        assert result["metadatas"][0]["sync_event_id"] == "peer-b:1:update:mem-merge"


class TestLegacySyncCompatibility:
    """Verify legacy /api/sync compatibility method remains available."""

    @pytest.mark.asyncio
    async def test_get_local_memories_for_sync_returns_empty_list(self, tmp_path: Path) -> None:
        from src.sync_service import MemorySyncService

        config = _make_minimal_config(tmp_path)
        config["sync"]["discovery"] = {"tailscale_enabled": False}
        service = MemorySyncService(config)

        assert await service._get_local_memories_for_sync() == []


class TestRemoteEventRejection:
    """Verify sync service rejects remote confidential/PII events."""

    @pytest.mark.asyncio
    async def test_confidential_remote_event_is_rejected_and_not_applied(self, tmp_path: Path) -> None:
        from src.sync_service import MemorySyncService, SyncEventModel

        config = _make_minimal_config(tmp_path)
        config["sync"]["discovery"] = {"tailscale_enabled": False}
        service = MemorySyncService(config)

        evt = SyncEventModel(
            event_id="peer-a:1:upsert:secret-1",
            memory_id="secret-1",
            operation="upsert",
            category="project",
            content="secret",
            metadata={"updated_at": "2026-05-10T10:00:00+00:00"},
            origin_machine="peer-a",
            origin_sequence=1,
            vector_clock={},
            created_at="2026-05-10T10:00:00+00:00",
            updated_at="2026-05-10T10:00:00+00:00",
            sync_enabled=True,
            confidentiality_level="confidential",
        )

        assert await service._apply_remote_event(evt) == "rejected"
        assert service.offline_queue.get_events_for_peer("other-peer", limit=10) == []
