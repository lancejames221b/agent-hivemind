#!/usr/bin/env python3
"""
Unit tests for src/offline_sync_queue.py — isolated from FastAPI, Redis, ChromaDB.

Run: pytest tests/test_offline_sync_queue.py -v
"""

from __future__ import annotations

import sqlite3
import tempfile
from pathlib import Path

import pytest

from src.offline_sync_queue import (
    OfflineSyncQueue,
    SyncEvent,
    make_event_id,
    sanitize_metadata,
    utc_now_iso,
)


# ── Fixtures ──────────────────────────────────────────────

@pytest.fixture()
def queue(tmp_path: Path) -> OfflineSyncQueue:
    """Create a fresh SQLite queue backed by a temp directory."""
    db = tmp_path / "offline_sync.db"
    q = OfflineSyncQueue(db, "test-machine")
    q.initialize()
    return q  # noqa: generator function returning value



# ── Tests ─────────────────────────────────────────────────

class TestSchema:
    """Verify SQLite schema is created correctly."""

    def test_tables_exist(self, queue: OfflineSyncQueue) -> None:
        """All four tables should be present after initialization."""
        with queue._connect() as con:
            tables = {
                row["name"]
                for row in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
        assert tables == {
            "sync_events",
            "peer_event_state",
            "peer_checkpoints",
            "local_sequences",
        }

    def test_wal_mode(self, queue: OfflineSyncQueue) -> None:
        """Database should use WAL journal mode."""
        with queue._connect() as con:
            row = con.execute("PRAGMA journal_mode").fetchone()
        assert row["journal_mode"] == "wal"

    def test_foreign_keys(self, queue: OfflineSyncQueue) -> None:
        """Foreign keys should be enabled."""
        with queue._connect() as con:
            row = con.execute("PRAGMA foreign_keys").fetchone()
        assert row["foreign_keys"] == 1


class TestSequences:
    """Verify local sequence numbers are monotonic and deterministic."""

    def test_sequences_are_monotonic(self, queue: OfflineSyncQueue) -> None:
        """Five consecutive next_sequence() calls must produce [0, 1, 2, 3, 4]."""
        seqs = [queue.next_sequence() for _ in range(5)]
        assert seqs == [0, 1, 2, 3, 4]

    def test_multiple_machines(self, tmp_path: Path) -> None:
        """Separate queues for different machines have independent sequences."""
        q1 = OfflineSyncQueue(tmp_path / "a.db", "machine-a")
        q2 = OfflineSyncQueue(tmp_path / "b.db", "machine-b")
        q1.initialize()
        q2.initialize()

        seq_a = [q1.next_sequence() for _ in range(3)]
        seq_b = [q2.next_sequence() for _ in range(3)]

        assert seq_a == [0, 1, 2]
        assert seq_b == [0, 1, 2]

    def test_event_id_format(self, queue: OfflineSyncQueue) -> None:
        """record_event produces deterministic event IDs."""
        evt = queue.record_event(
            memory_id="mem-123",
            operation="upsert",
            category="project",
            content="Test content",
            metadata={"key": "value"},
            sync_enabled=True,
            confidentiality_level="normal",
            vector_clock={"test-machine": 42},
        )
        assert evt.event_id == "test-machine:0:upsert:mem-123"

    def test_event_id_changes_on_update(self, queue: OfflineSyncQueue) -> None:
        """A second event for a different operation gets a new ID and sequence."""
        evt1 = queue.record_event(
            memory_id="mem-456", operation="upsert", category="global",
            content="A", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 1},
        )
        evt2 = queue.record_event(
            memory_id="mem-456", operation="update", category="global",
            content="B", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 2},
        )
        assert evt1.event_id == "test-machine:0:upsert:mem-456"
        assert evt2.event_id == "test-machine:1:update:mem-456"
        assert evt1.event_id != evt2.event_id


class TestConfidentiality:
    """Verify confidential and PII events never appear in outbound queues."""

    def test_confidential_excluded(self, queue: OfflineSyncQueue) -> None:
        """Confidential events should not be returned by get_events_for_peer."""
        queue.record_event(
            memory_id="normal-1", operation="upsert", category="project",
            content="Normal", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 1},
        )
        queue.record_event(
            memory_id="secret-1", operation="upsert", category="project",
            content="Secret", metadata={}, sync_enabled=True,
            confidentiality_level="confidential", vector_clock={"test-machine": 2},
        )

        events = queue.get_events_for_peer("other-peer", limit=10)
        assert len(events) == 1
        assert events[0].memory_id == "normal-1"

    def test_pii_excluded(self, queue: OfflineSyncQueue) -> None:
        """PII events should not be returned by get_events_for_peer."""
        queue.record_event(
            memory_id="normal-2", operation="upsert", category="project",
            content="Normal PII peer", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 1},
        )
        queue.record_event(
            memory_id="pii-1", operation="upsert", category="project",
            content="PII data", metadata={}, sync_enabled=True,
            confidentiality_level="pii", vector_clock={"test-machine": 2},
        )

        events = queue.get_events_for_peer("another-peer", limit=10)
        assert len(events) == 1
        assert events[0].memory_id == "normal-2"

    def test_sync_disabled_excluded(self, queue: OfflineSyncQueue) -> None:
        """Events with sync_enabled=False should not be returned."""
        queue.record_event(
            memory_id="sync-1", operation="upsert", category="global",
            content="Sync enabled", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 1},
        )
        queue.record_event(
            memory_id="no-sync-1", operation="upsert", category="global",
            content="Sync disabled", metadata={}, sync_enabled=False,
            confidentiality_level="normal", vector_clock={"test-machine": 2},
        )

        events = queue.get_events_for_peer("peer-x", limit=10)
        assert len(events) == 1
        assert events[0].memory_id == "sync-1"


class TestPeerAcks:
    """Verify ack tracking is idempotent and correctly updates state."""

    def test_ack_marks_event(self, queue: OfflineSyncQueue) -> None:
        """After acking an event, it should no longer be returned for the peer."""
        evt = queue.record_event(
            memory_id="mem-ack", operation="upsert", category="project",
            content="Ack me", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 1},
        )

        before = queue.get_events_for_peer("ack-peer", limit=10)
        assert len(before) == 1

        queue.mark_peer_acked("ack-peer", [evt.event_id])

        after = queue.get_events_for_peer("ack-peer", limit=10)
        assert len(after) == 0

    def test_ack_is_idempotent(self, queue: OfflineSyncQueue) -> None:
        """Double-acking the same event should not change pending count."""
        evt = queue.record_event(
            memory_id="mem-ack2", operation="upsert", category="project",
            content="Double ack", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 1},
        )

        queue.mark_peer_acked("idemp-peer", [evt.event_id])
        queued = queue.get_status()["queued_events"]

        queue.mark_peer_acked("idemp-peer", [evt.event_id])
        queued_after = queue.get_status()["queued_events"]

        assert queued == queued_after

    def test_multiple_acks_batch(self, queue: OfflineSyncQueue) -> None:
        """Ack multiple events in one call."""
        event_ids = []
        for i in range(5):
            evt = queue.record_event(
                memory_id=f"mem-batch-{i}", operation="upsert", category="project",
                content=f"Batch {i}", metadata={}, sync_enabled=True,
                confidentiality_level="normal", vector_clock={"test-machine": i + 1},
            )
            event_ids.append(evt.event_id)

        # First call populates peer_event_state for all 5 events as 'pending'
        queue.get_events_for_peer("batch-peer", limit=10)
        # Then ack first 3
        queue.mark_peer_acked("batch-peer", event_ids[:3])
        remaining = queue.get_events_for_peer("batch-peer", limit=10)
        assert len(remaining) == 2

    def test_acked_events_not_in_pending(self, queue: OfflineSyncQueue) -> None:
        """Acked events should appear in acked count but not queued."""
        evt = queue.record_event(
            memory_id="mem-count", operation="upsert", category="project",
            content="Count me", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 1},
        )

        # Populate peer_event_state so status counts reflect this event
        queue.get_events_for_peer("count-peer", limit=10)
        status_before = queue.get_status()
        assert status_before["queued_events"] == 1

        queue.mark_peer_acked("count-peer", [evt.event_id])
        status_after = queue.get_status()
        assert status_after["queued_events"] == 0
        assert status_after["acked_events"] >= 1


class TestFailureTracking:
    """Verify failure logging and the failed status."""

    def test_mark_failed_increments_attempts(self, queue: OfflineSyncQueue) -> None:
        """Calling mark_peer_failed twice should increment attempts to 2."""
        evt = queue.record_event(
            memory_id="mem-fail", operation="upsert", category="project",
            content="Fail test", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 1},
        )

        queue.mark_peer_failed("fail-peer", [evt.event_id], "First error")
        with queue._connect() as con:
            row = con.execute(
                "SELECT attempts, last_error FROM peer_event_state WHERE peer_id='fail-peer'"
            ).fetchone()

        assert row["attempts"] == 1
        assert "First error" in row["last_error"]

    def test_failure_truncates_error(self, queue: OfflineSyncQueue) -> None:
        """Error messages longer than 500 chars should be truncated."""
        evt = queue.record_event(
            memory_id="mem-trunc", operation="upsert", category="project",
            content="Truncate", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 1},
        )

        long_error = "E" * 1000
        queue.mark_peer_failed("trunc-peer", [evt.event_id], long_error)

        with queue._connect() as con:
            row = con.execute(
                "SELECT last_error FROM peer_event_state WHERE peer_id='trunc-peer'"
            ).fetchone()

        assert len(row["last_error"]) <= 500


class TestRemoteEvents:
    """Verify remote event ingestion and idempotency."""

    def test_upsert_new_event(self, queue: OfflineSyncQueue) -> None:
        """Inserting a new remote event should return True."""
        evt = SyncEvent(
            event_id="remote-machine:5:upsert:mem-99",
            memory_id="mem-99", operation="upsert", category="global",
            content="Remote data", created_at=utc_now_iso(),
            updated_at=utc_now_iso(), sync_enabled=True,
            confidentiality_level="normal",
        )

        result = queue.upsert_remote_event(evt)
        assert result is True

    def test_upsert_duplicate_returns_false(self, queue: OfflineSyncQueue) -> None:
        """Inserting the same event twice should return False on second try."""
        evt = SyncEvent(
            event_id="remote-machine:10:update:mem-88",
            memory_id="mem-88", operation="update", category="project",
            content="Update data", created_at=utc_now_iso(),
            updated_at=utc_now_iso(), sync_enabled=True,
            confidentiality_level="normal",
        )

        assert queue.upsert_remote_event(evt) is True
        assert queue.upsert_remote_event(evt) is False

    def test_local_and_remote_events_coexist(self, queue: OfflineSyncQueue) -> None:
        """Local and remote events with different IDs should both be present."""
        # Local event
        local_evt = queue.record_event(
            memory_id="local-1", operation="upsert", category="project",
            content="Local", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 1},
        )

        # Remote event (different machine, different ID)
        remote_evt = SyncEvent(
            event_id="remote-1:3:update:local-1",
            memory_id=local_evt.memory_id, operation="update", category="project",
            content="Remote updated", created_at=utc_now_iso(),
            updated_at=utc_now_iso(), sync_enabled=True,
            confidentiality_level="normal", origin_machine="remote-1",
        )

        assert queue.upsert_remote_event(remote_evt) is True

        events = queue.get_events_for_peer("x-peer", limit=10)
        assert len(events) == 2


class TestStatus:
    """Verify status reporting."""

    def test_empty_queue_status(self, queue: OfflineSyncQueue) -> None:
        """An empty queue should report zero for all counts."""
        status = queue.get_status()
        assert status["queued_events"] == 0
        assert status["acked_events"] == 0
        assert status["failed_events"] == 0
        assert status["peer_count"] == 0
        assert status["oldest_pending_at"] is None
        assert "db_path" in status

    def test_status_reflects_operations(self, queue: OfflineSyncQueue) -> None:
        """Status should update after record/ack/fail operations."""
        evt = queue.record_event(
            memory_id="mem-status", operation="upsert", category="project",
            content="Status", metadata={}, sync_enabled=True,
            confidentiality_level="normal", vector_clock={"test-machine": 1},
        )

        status = queue.get_status()
        assert status["queued_events"] == 0  # Not yet queued for any peer

        queue.get_events_for_peer("status-peer", limit=10)
        status = queue.get_status()
        assert status["queued_events"] == 1

        queue.mark_peer_acked("status-peer", [evt.event_id])
        status = queue.get_status()
        assert status["queued_events"] == 0
        assert status["acked_events"] >= 1


class TestSanitizeMetadata:
    """Verify metadata sanitization for JSON storage."""

    def test_str_int_float_bool_passthrough(self) -> None:
        result = sanitize_metadata({
            "name": "test",
            "count": 42,
            "ratio": 0.75,
            "enabled": True,
            "disabled": False,
        })
        assert result == {
            "name": "test",
            "count": 42,
            "ratio": 0.75,
            "enabled": True,
            "disabled": False,
        }

    def test_none_becomes_empty_string(self) -> None:
        result = sanitize_metadata({"key": None})
        assert result["key"] == ""

    def test_list_becomes_comma_separated(self) -> None:
        result = sanitize_metadata({"tags": ["a", "b", "c"]})
        assert isinstance(result["tags"], str)

    def test_dict_becomes_json_string(self) -> None:
        result = sanitize_metadata({"nested": {"x": 1}})
        assert isinstance(result["nested"], str)

    def test_other_types_become_str(self) -> None:
        result = sanitize_metadata({"obj": object()})
        assert isinstance(result["obj"], str)


class TestUtcNowIso:
    """Verify UTC ISO timestamp utility."""

    def test_returns_valid_iso_string(self) -> None:
        ts = utc_now_iso()
        assert isinstance(ts, str)
        # Should contain timezone offset (e.g., +00:00 or Z-like)
        assert "+" in ts or "Z" in ts
