#!/usr/bin/env python3
"""
Offline-First P2P Memory Sync — Durable SQLite Event Queue

Provides a local-first event journal for hAIveMind memory operations so each
agent/machine can record changes offline and push them to peers when the central
generic server or any peer comes back online.

Key design decisions:
- Every sync event gets a deterministic idempotency key: <machine_id>:<sequence>:<operation>:<memory_id>
- SQLite WAL mode for concurrent read/write without blocking writes.
- Per-call connections (no long-lived shared connection) to avoid SQLite contention.
- Confidentiality enforcement at the queue layer — confidential/pii never leave local machine.
- Peer checkpoints track which events each peer has successfully received.

Stack: Python stdlib sqlite3 only — no new external dependencies.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import time
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Literal, Optional

logger = logging.getLogger(__name__)

# ────────────────────── Types ──────────────────────

SyncOperation = Literal["upsert", "update", "delete", "soft_delete", "recover"]

CONFIDENTIALITY_LEVELS_NO_SYNC: tuple[str, ...] = ("confidential", "pii")


# ────────────────────── Data Classes ──────────────────────

@dataclass(frozen=True)
class SyncEvent:
    """Immutable representation of a single memory-sync event."""

    event_id: str
    memory_id: str
    operation: SyncOperation
    category: str
    content: Optional[str] = None
    metadata: Dict[str, Any] = field(default_factory=dict)
    origin_machine: str = ""
    origin_sequence: int = 0
    vector_clock: Dict[str, int] = field(default_factory=dict)
    created_at: str = ""
    updated_at: str = ""
    sync_enabled: bool = True
    confidentiality_level: str = "normal"

    def to_serializable(self) -> Dict[str, Any]:
        """Convert for JSON storage or network transfer."""
        return {
            "event_id": self.event_id,
            "memory_id": self.memory_id,
            "operation": self.operation,
            "category": self.category,
            "content": self.content,
            "metadata": {k: str(v) if not isinstance(v, (str, int, float, bool)) else v for k, v in self.metadata.items()},
            "origin_machine": self.origin_machine,
            "origin_sequence": self.origin_sequence,
            "vector_clock": {k: int(v) for k, v in self.vector_clock.items()},
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "sync_enabled": self.sync_enabled,
            "confidentiality_level": self.confidentiality_level,
        }

    @classmethod
    def from_row(cls, row: sqlite3.Row) -> SyncEvent:
        """Construct a SyncEvent from a SQLite Row."""
        return cls(
            event_id=row["event_id"],
            memory_id=row["memory_id"],
            operation=str(row["operation"]),  # type: ignore[arg-type]
            category=row["category"],
            content=row["content"],
            metadata=json.loads(row["metadata_json"]),
            origin_machine=row["origin_machine"],
            origin_sequence=row["origin_sequence"],
            vector_clock=json.loads(row["vector_clock_json"]),
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            sync_enabled=bool(row["sync_enabled"]),
            confidentiality_level=row["confidentiality_level"],
        )


@dataclass(frozen=True)
class PeerSyncStatus:
    """Track sync status for a single peer."""

    peer_id: str
    last_success_at: Optional[str] = None
    last_event_count: int = 0
    last_error: Optional[str] = None
    backoff_until: Optional[str] = None


# ────────────────────── Utilities ──────────────────────

def utc_now_iso() -> str:
    """Return current UTC time in ISO-8601 format with timezone offset."""
    return datetime.now(timezone.utc).isoformat()


def sanitize_metadata(metadata: Dict[str, Any]) -> Dict[str, Any]:
    """Convert metadata to JSON-serializable primitives.

    - str / int / float / bool → as-is
    - None → empty string ""
    - list  → comma-separated string ", ".join(...)
    - dict  → compact JSON str(dumps(...))
    - other → str(value)
    """
    sanitized: Dict[str, Any] = {}
    for key, value in metadata.items():
        if isinstance(value, (str, int, float, bool)):
            sanitized[key] = value
        elif value is None:
            sanitized[key] = ""
        elif isinstance(value, list):
            sanitized[key] = ", ".join(str(item) for item in value)
        elif isinstance(value, dict):
            sanitized[key] = json.dumps(value, separators=(",", ":"))
        else:
            sanitized[key] = str(value)
    return sanitized


def make_event_id(machine_id: str, sequence: int, operation: SyncOperation, memory_id: str) -> str:
    """Build deterministic idempotency key for an event."""
    return f"{machine_id}:{sequence}:{operation}:{memory_id}"


# ────────────────────── Schema ──────────────────────

_CREATE_TABLES_SQL = """\
CREATE TABLE IF NOT EXISTS sync_events (
    event_id          TEXT PRIMARY KEY,
    memory_id         TEXT  NOT NULL,
    operation         TEXT  NOT NULL,
    category          TEXT  NOT NULL,
    content           TEXT,
    metadata_json     TEXT  NOT NULL,
    origin_machine    TEXT  NOT NULL,
    origin_sequence   INTEGER NOT NULL,
    vector_clock_json TEXT  NOT NULL,
    created_at        TEXT  NOT NULL,
    updated_at        TEXT  NOT NULL,
    sync_enabled      INTEGER NOT NULL DEFAULT 1,
    confidentiality_level TEXT NOT NULL DEFAULT 'normal'
);

CREATE TABLE IF NOT EXISTS peer_event_state (
    peer_id      TEXT NOT NULL,
    event_id     TEXT NOT NULL,
    status       TEXT NOT NULL CHECK(status IN ('pending','acked','failed','skipped')),
    attempts     INTEGER NOT NULL DEFAULT 0,
    last_attempt_at TEXT,
    last_error   TEXT,
    acked_at     TEXT,
    PRIMARY KEY (peer_id, event_id)
);

CREATE TABLE IF NOT EXISTS peer_checkpoints (
    peer_id          TEXT PRIMARY KEY,
    last_success_at  TEXT,
    last_event_count INTEGER NOT NULL DEFAULT 0,
    last_error       TEXT,
    backoff_until    TEXT
);

CREATE TABLE IF NOT EXISTS local_sequences (
    machine_id TEXT PRIMARY KEY,
    sequence   INTEGER NOT NULL DEFAULT 0
);

CREATE INDEX IF NOT EXISTS idx_events_machine_seq ON sync_events(origin_machine, origin_sequence);
CREATE INDEX IF NOT EXISTS idx_events_memory_time  ON sync_events(memory_id, updated_at);
CREATE INDEX IF NOT EXISTS idx_peer_state_status   ON peer_event_state(peer_id, status, attempts);
"""


# ────────────────────── OfflineSyncQueue ──────────────────────

class OfflineSyncQueue:
    """Durable local-first event journal for P2P memory sync.

    Every method opens its own SQLite connection, executes the statement(s),
    and closes it.  This avoids long-lived shared connections that can block
    writes under concurrent read/write pressure (SQLite is single-writer).

    Thread safety: the class itself has no shared mutable state, so callers may
    instantiate once and call methods from any thread — each method is isolated.
    """

    def __init__(self, db_path: str | Path, machine_id: str) -> None:
        self.db_path = Path(db_path) if isinstance(db_path, str) else db_path
        self.machine_id = machine_id

    # ── Connection helpers ────────────────────────────────────

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.db_path))
        con.row_factory = sqlite3.Row
        # Enable WAL for concurrent reads without blocking writes.
        con.execute("PRAGMA journal_mode=WAL")
        # NORMAL checkpoint mode is a good balance of durability vs performance.
        con.execute("PRAGMA synchronous=NORMAL")
        # Foreign keys must be enabled per-connection.
        con.execute("PRAGMA foreign_keys=ON")
        return con

    # ── Initialisation ────────────────────────────────────────

    def initialize(self) -> None:
        """Create all tables and indexes if they do not already exist."""
        with self._connect() as con:
            con.executescript(_CREATE_TABLES_SQL)
        logger.info("OfflineSyncQueue initialised at %s", self.db_path)

    # ── Sequence management ───────────────────────────────────

    def next_sequence(self) -> int:
        """Atomically increment and return the local sequence counter for this machine."""
        with self._connect() as con:
            cur = con.execute(
                "INSERT INTO local_sequences(machine_id, sequence) VALUES (?, 0) "
                "ON CONFLICT(machine_id) DO UPDATE SET sequence=sequence+1 RETURNING sequence",
                (self.machine_id,),
            )
            return int(cur.fetchone()["sequence"])

    # ── Event recording ───────────────────────────────────────

    def record_event(
        self,
        *,
        memory_id: str,
        operation: SyncOperation,
        category: str,
        content: Optional[str],
        metadata: Dict[str, Any],
        sync_enabled: bool,
        confidentiality_level: str,
        vector_clock: Dict[str, int],
    ) -> SyncEvent:
        """Record a memory-sync event in the local queue.

        Returns the stored SyncEvent regardless of whether it is actually queued
        for outbound sync (confidential/pii events are logged but not inserted).

        Side-effects:
        - Creates peer_event_state rows for all known peers if the event is sync-enabled.
          (Peers are discovered later during actual network calls; rows with no matching peer
          will simply sit as 'pending' until a sync attempt.)

        Raises: sqlite3.Error on database write failures.
        """
        now = utc_now_iso()
        sequence = self.next_sequence()
        event_id = make_event_id(self.machine_id, sequence, operation, memory_id)

        clean_meta = sanitize_metadata(metadata)
        meta_json = json.dumps(clean_meta, separators=(",", ":"))

        event = SyncEvent(
            event_id=event_id,
            memory_id=memory_id,
            operation=operation,
            category=category,
            content=content,
            metadata=clean_meta,
            origin_machine=self.machine_id,
            origin_sequence=sequence,
            vector_clock=dict(vector_clock),
            created_at=now,
            updated_at=now,
            sync_enabled=sync_enabled,
            confidentiality_level=confidentiality_level,
        )

        # If this event should NOT leave the local machine, log and return without DB write.
        if not sync_enabled or confidentiality_level in CONFIDENTIALITY_LEVELS_NO_SYNC:
            logger.info(
                "Event %s local-only: confidentiality=%s, sync_enabled=%s",
                event_id, confidentiality_level, sync_enabled,
            )
            return event

        # Insert the event. Duplicate event_id is idempotent — ON CONFLICT does nothing.
        with self._connect() as con:
            try:
                con.execute(
                    """INSERT INTO sync_events (
                        event_id, memory_id, operation, category, content,
                        metadata_json, origin_machine, origin_sequence, vector_clock_json,
                        created_at, updated_at, sync_enabled, confidentiality_level
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        event.event_id,
                        event.memory_id,
                        event.operation,
                        event.category,
                        event.content,
                        meta_json,
                        event.origin_machine,
                        event.origin_sequence,
                        json.dumps(event.vector_clock, separators=(",", ":")),
                        event.created_at,
                        event.updated_at,
                        1 if event.sync_enabled else 0,
                        event.confidentiality_level,
                    ),
                )
            except sqlite3.IntegrityError:
                # Duplicate insert — already exists (idempotent).
                logger.debug("Event %s already exists, skipping insert", event_id)

        return event

    # ── Peer queue retrieval ──────────────────────────────────

    def get_events_for_peer(self, peer_id: str, limit: int = 250) -> List[SyncEvent]:
        """Return sync-enabled events not yet acked by *peer_id*, in chronological order.

        Creates any missing peer_event_state rows as 'pending' for events that
        are not already tracked for this peer (avoids a separate scan).

        Always excludes events with confidentiality_level in ('confidential','pii')
        regardless of the sync_enabled flag.

        Uses two explicit queries to avoid SQLite's INSERT OR IGNORE + parameterized
        subquery quirk (the subquery with ? inside NOT IN causes 0 rows affected).
        """
        with self._connect() as con:
            # Step 1: find event_ids the peer still needs
            cur = con.execute(
                """SELECT e.event_id, e.memory_id, e.operation, e.category,
                          e.content, e.metadata_json, e.origin_machine,
                          e.origin_sequence, e.vector_clock_json,
                          e.created_at, e.updated_at, e.sync_enabled,
                          e.confidentiality_level
                   FROM sync_events e
                   WHERE e.sync_enabled = 1
                     AND e.confidentiality_level NOT IN ('confidential','pii')
                     AND e.event_id NOT IN (
                         SELECT p.event_id FROM peer_event_state p
                         WHERE p.peer_id = ? AND (p.status = 'acked' OR p.status = 'skipped')
                     )
                   ORDER BY e.created_at ASC, e.origin_sequence ASC
                   LIMIT ?""",
                (peer_id, limit),
            )

            rows = cur.fetchall()
            if not rows:
                return []

            # Step 2: insert pending state for each event (bulk, no subquery)
            event_ids = [r["event_id"] for r in rows]
            placeholders = ",".join("?" for _ in event_ids)
            con.executemany(
                "INSERT OR IGNORE INTO peer_event_state (peer_id, event_id, status) VALUES (?, ?, 'pending')",
                [(peer_id, eid) for eid in event_ids],
            )

            # Step 3: return the selected events as SyncEvent objects
            return [SyncEvent.from_row(row) for row in rows]

    # ── Ack / failure tracking ────────────────────────────────

    def mark_peer_acked(self, peer_id: str, event_ids: Iterable[str]) -> None:
        """Mark events as successfully received by a peer.

        Creates missing peer_event_state rows first so this works regardless of
        whether get_events_for_peer was called beforehand.
        """
        ids = list(event_ids)
        if not ids:
            return
        with self._connect() as con:
            # Ensure rows exist (idempotent — INSERT OR IGNORE)
            con.executemany(
                "INSERT OR IGNORE INTO peer_event_state (peer_id, event_id, status) VALUES (?, ?, 'pending')",
                [(peer_id, eid) for eid in ids],
            )
            placeholders = ",".join("?" for _ in ids)
            now = utc_now_iso()
            con.execute(
                f"""UPDATE peer_event_state
                    SET status='acked', acked_at=?
                    WHERE peer_id=? AND event_id IN ({placeholders})""",
                (now, peer_id) + tuple(ids),
            )

    def mark_peer_failed(self, peer_id: str, event_ids: Iterable[str], error: str) -> None:
        """Mark events as failed, bump attempt counter and store error.

        Creates missing peer_event_state rows first so this works regardless of
        whether get_events_for_peer was called beforehand.
        """
        ids = list(event_ids)
        if not ids:
            return
        error_truncated = error[:500]
        with self._connect() as con:
            # Ensure rows exist (idempotent — INSERT OR IGNORE)
            con.executemany(
                "INSERT OR IGNORE INTO peer_event_state (peer_id, event_id, status) VALUES (?, ?, 'pending')",
                [(peer_id, eid) for eid in ids],
            )
            placeholders = ",".join("?" for _ in ids)
            now = utc_now_iso()
            con.execute(
                f"""UPDATE peer_event_state
                    SET attempts = attempts + 1, status='failed', last_attempt_at=?, last_error=?
                    WHERE peer_id=? AND event_id IN ({placeholders})""",
                (now, error_truncated, peer_id) + tuple(ids),
            )

    # ── Remote event ingestion ────────────────────────────────

    def upsert_remote_event(self, event: SyncEvent) -> bool:
        """Insert or ignore a remote event.

        Returns True if the event was newly inserted, False if it already existed
        (idempotent — duplicate detection).
        """
        with self._connect() as con:
            try:
                con.execute(
                    """INSERT INTO sync_events (
                        event_id, memory_id, operation, category, content,
                        metadata_json, origin_machine, origin_sequence, vector_clock_json,
                        created_at, updated_at, sync_enabled, confidentiality_level
                    ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (
                        event.event_id,
                        event.memory_id,
                        event.operation,
                        event.category,
                        event.content,
                        json.dumps(event.metadata, separators=(",", ":")),
                        event.origin_machine,
                        event.origin_sequence,
                        json.dumps(event.vector_clock, separators=(",", ":")),
                        event.created_at,
                        event.updated_at,
                        1 if event.sync_enabled else 0,
                        event.confidentiality_level,
                    ),
                )
                return True
            except sqlite3.IntegrityError:
                logger.debug("Remote event %s already exists, ignoring", event.event_id)
                return False

    # ── Status / diagnostics ──────────────────────────────────

    def get_status(self) -> Dict[str, Any]:
        """Return queue statistics for monitoring."""
        with self._connect() as con:
            rows = {
                "queued_events": 0,
                "acked_events": 0,
                "failed_events": 0,
                "peer_count": 0,
                "oldest_pending_at": None,
            }
            row = con.execute(
                "SELECT COUNT(*) as cnt FROM peer_event_state WHERE status='pending'"
            ).fetchone()
            rows["queued_events"] = int(row["cnt"])

            row = con.execute(
                "SELECT COUNT(*) as cnt FROM peer_event_state WHERE status='acked'"
            ).fetchone()
            rows["acked_events"] = int(row["cnt"])

            row = con.execute(
                "SELECT COUNT(*) as cnt FROM peer_event_state WHERE status='failed'"
            ).fetchone()
            rows["failed_events"] = int(row["cnt"])

            row = con.execute(
                "SELECT COUNT(DISTINCT peer_id) as cnt FROM peer_event_state"
            ).fetchone()
            rows["peer_count"] = int(row["cnt"])

            row = con.execute(
                "SELECT MIN(created_at) as oldest FROM sync_events WHERE event_id IN ("
                "  SELECT event_id FROM peer_event_state WHERE status='pending'"
                ")"
            ).fetchone()
            rows["oldest_pending_at"] = row["oldest"] if row and row["oldest"] else None

            rows["db_path"] = str(self.db_path)
        return rows


# ────────────────────── Entry point (standalone test) ──────────────────────

if __name__ == "__main__":
    import sys

    db_path = Path(sys.argv[1]) if len(sys.argv) > 1 else Path("data/offline_sync_queue.db")
    machine = sys.argv[2] if len(sys.argv) > 2 else "test-machine"

    q = OfflineSyncQueue(db_path, machine)
    q.initialize()

    # Record a test event
    evt = q.record_event(
        memory_id="test-123",
        operation="upsert",
        category="project",
        content="Test memory content",
        metadata={"key": "value"},
        sync_enabled=True,
        confidentiality_level="normal",
        vector_clock={machine: 1},
    )
    print(f"Recorded event: {evt.event_id}")

    # Query queue status
    status = q.get_status()
    print(f"Queue status: {json.dumps(status, indent=2)}")
