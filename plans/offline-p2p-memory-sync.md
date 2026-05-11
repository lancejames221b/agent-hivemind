# Research conducted

## Memory

- Local `./MEMORY.md`: not present.
- Prior repo plans under `./plans`: directory did not exist before this plan.
- hAIveMind MCP: unavailable in this Pi session. Attempted `mcp haivemind.search_memories` and `mcp connect haivemind`; both failed because the registered MCP command still points at `/home/lj/dev/haivemind/haivemind-mcp-server/venv/bin/python` (`ENOENT`). Local `.mcp.json` was updated to `/usr/bin/python3` + `/home/yari/Dev/haivemind/src/memory_server.py`, but the running MCP gateway kept the stale command and likely needs a Pi/session restart to reload.
- External `generic` memory via mcporter: attempted `ssh -o ConnectTimeout=5 generic 'mcporter call haivemind.search_memories ...'`; failed with `No route to host`, matching the user report that generic is offline.
- Key facts from repo inspection:
  - `src/memory_server.py` stores memories in per-category ChromaDB collections and only treats Redis as an optional fast cache / agent coordination bridge; if Redis fails, ChromaDB storage still succeeds.
  - `src/sync_service.py` already has a REST `/api/sync` endpoint, Tailscale discovery, simple in-memory `vector_clock`, confidentiality filters for `confidential`/`pii`, and timestamp-based merge, but it syncs full collection snapshots and does not persist an outbox or sync checkpoints.
  - `config/config.json` currently has `sync.enable_remote_sync`, `sync.sync_interval`, `sync.conflict_resolution`, and Tailscale machine discovery.
  - `requirements.txt` currently allows FastAPI, Uvicorn, Redis, ChromaDB, Pydantic, httpx; SQLite is available from Python stdlib and should be used for the durable offline queue to avoid adding a new dependency.

## Web research

Search queries run:

1. `FastAPI current stable version Pydantic Redis Python httpx uvicorn latest stable May 2026`
2. `ChromaDB latest stable version PersistentClient docs collection add update get May 2026`
3. `offline-first sync architecture vector clocks CRDT local outbox queue conflict resolution pattern`
4. `Redis Streams reliable queue Python redis-py consumer groups offline sync pattern`
5. `redis-py latest stable version 2026 redis Python client release`
6. `httpx latest stable version 2026 release uvicorn latest stable pydantic latest stable`
7. `uvicorn latest stable version 2026 release PyPI`

Versions / docs cited:

- FastAPI: `0.136.1` release published 2026-04-23; release note says it updates Pydantic v2 code to address deprecations. Source: https://github.com/fastapi/fastapi/releases/tag/0.136.1
- Pydantic: `2.13.4` release published 2026-05-06. Source: https://github.com/pydantic/pydantic/releases/tag/v2.13.4
- ChromaDB / Chroma: latest stable release observed `1.5.9` (2026-05-05); docs quote `client = chromadb.PersistentClient(path="/path/to/save/to")`. Sources: https://github.com/chroma-core/chroma/releases and https://docs.trychroma.com/docs/run-chroma/clients
- redis-py: latest stable observed `7.2.1`; `8.0.0b2` is pre-release and must not be targeted. Source: https://github.com/redis/redis-py/releases/tag/v7.2.1
- httpx: latest stable release page still shows `0.28.1` (2024-12-06). Source: https://github.com/encode/httpx/releases
- Uvicorn: latest observed `0.46.0` on PyPI (2026-04-23). Source: https://pypi.org/project/uvicorn/
- Redis Streams docs: redis-py 7.4 docs show stream groups with consumer group examples; Redis docs describe `XREADGROUP` and pending entries. Sources: https://redis.readthedocs.io/en/stable/examples/redis-stream-example.html and https://redis.io/docs/latest/commands/xreadgroup/

Failure modes researched / mitigations:

1. Offline-first systems lose writes when network calls are inline with user writes. Mitigation: memory writes must first commit to ChromaDB and a durable SQLite outbox in the same local process; network sync runs later and never blocks `store_memory`.
2. Peer sync duplicates or corrupts records after retries. Mitigation: every sync event gets a deterministic idempotency key (`event_id`), per-peer checkpoints, vector clocks, and merge logic that treats repeated events as no-ops.

# Plan: offline-p2p-memory-sync

**Task**: Add local-first, per-agent hAIveMind memory sync so each agent/machine saves memories locally when generic or another central server is offline, then pushes and pulls queued changes when peers return. Replace full-snapshot sync with a durable event outbox + idempotent peer merge while preserving existing confidentiality rules.

**Scope**: In scope: backend sync design, SQLite outbox/checkpoint store, memory write hooks, REST sync endpoints, peer retry loop, tests, and config. Out of scope: UI dashboard, migrating existing ChromaDB data into a new database, changing embeddings, changing MCP tool names, or syncing `confidential`/`pii` memories.

**Stack**: Backend uses Python 3 stdlib `sqlite3`, FastAPI (`0.136.1` current), Pydantic v2 (`2.13.4` current), ChromaDB PersistentClient (`1.5.9` current), httpx (`0.28.1` current), redis-py stable (`7.2.1` current, optional only), Uvicorn (`0.46.0` current), and Tailscale host discovery already in repo. If a future UI is added, use Lance defaults exactly: Next.js 15 App Router / React 19 / TypeScript strict / Tailwind v4 / shadcn/ui / Lucide, dark default, muted zinc neutrals + one emerald accent, no emoji in product UI, no spinners, keyboard reachable, WCAG AA.

**References**: Existing files `src/memory_server.py`, `src/sync_service.py`, `config/config.json`, `requirements.txt`; Chroma PersistentClient docs https://docs.trychroma.com/docs/run-chroma/clients; FastAPI release https://github.com/fastapi/fastapi/releases/tag/0.136.1; redis-py streams docs https://redis.readthedocs.io/en/stable/examples/redis-stream-example.html; offline-first pattern references from research above.

## Files

### `src/offline_sync_queue.py` — CREATE

**Purpose**: Provide a durable local SQLite event journal, peer checkpoint table, and retry metadata for offline-first memory sync.

**Imports**:

- `from __future__ import annotations`
- `import json`
- `import logging`
- `import sqlite3`
- `import time`
- `import uuid`
- `from dataclasses import dataclass`
- `from datetime import datetime, timezone`
- `from pathlib import Path`
- `from typing import Any, Dict, Iterable, List, Literal, Optional`

**Exports**:

- `SyncOperation = Literal["upsert", "update", "delete", "soft_delete", "recover"]`
- `@dataclass(frozen=True) class SyncEvent`
- `@dataclass(frozen=True) class PeerSyncStatus`
- `class OfflineSyncQueue`
- `def utc_now_iso() -> str`
- `def sanitize_metadata(metadata: Dict[str, Any]) -> Dict[str, Any]`

**Implementation directives**:

- Create SQLite file at `config["sync"]["offline_cache"]["path"]`, defaulting to `data/offline_sync_queue.db`; ensure parent directory exists with `Path(...).parent.mkdir(parents=True, exist_ok=True)`.
- On `OfflineSyncQueue.__init__(db_path: str, machine_id: str) -> None`, open no long-lived shared connection; every method uses a private connection via `_connect() -> sqlite3.Connection` with `row_factory = sqlite3.Row`, `PRAGMA journal_mode=WAL`, `PRAGMA synchronous=NORMAL`, and `PRAGMA foreign_keys=ON`.
- `initialize() -> None` creates tables:
  - `sync_events(event_id TEXT PRIMARY KEY, memory_id TEXT NOT NULL, operation TEXT NOT NULL, category TEXT NOT NULL, content TEXT, metadata_json TEXT NOT NULL, origin_machine TEXT NOT NULL, origin_sequence INTEGER NOT NULL, vector_clock_json TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL, sync_enabled INTEGER NOT NULL DEFAULT 1, confidentiality_level TEXT NOT NULL DEFAULT 'normal')`.
  - `peer_event_state(peer_id TEXT NOT NULL, event_id TEXT NOT NULL, status TEXT NOT NULL CHECK(status IN ('pending','acked','failed','skipped')), attempts INTEGER NOT NULL DEFAULT 0, last_attempt_at TEXT, last_error TEXT, acked_at TEXT, PRIMARY KEY(peer_id, event_id))`.
  - `peer_checkpoints(peer_id TEXT PRIMARY KEY, last_success_at TEXT, last_event_count INTEGER NOT NULL DEFAULT 0, last_error TEXT, backoff_until TEXT)`.
  - `local_sequences(machine_id TEXT PRIMARY KEY, sequence INTEGER NOT NULL)`.
  - indexes on `(origin_machine, origin_sequence)`, `(memory_id, updated_at)`, and `(peer_id, status, attempts)`.
- `next_sequence() -> int` increments `local_sequences.sequence` transactionally for `self.machine_id`; never use wall-clock time for the local sequence.
- `record_event(...) -> SyncEvent` accepts exact keyword-only args: `memory_id: str`, `operation: SyncOperation`, `category: str`, `content: Optional[str]`, `metadata: Dict[str, Any]`, `sync_enabled: bool`, `confidentiality_level: str`, `vector_clock: Dict[str, int]`; it returns the stored `SyncEvent`.
- `record_event` must skip durable queue writes and return a `SyncEvent` with `sync_enabled=False` when `confidentiality_level in {"confidential", "pii"}` or `sync_enabled is False`; these events remain local-only and are not inserted into `peer_event_state`.
- `event_id` format is `<machine_id>:<sequence>:<operation>:<memory_id>`; this makes retries idempotent and traceable.
- Store only JSON-serializable primitive metadata. `sanitize_metadata` must convert lists to comma-separated strings, dicts to compact JSON strings, `None` to empty string, and leave `str | int | float | bool` unchanged.
- `get_events_for_peer(peer_id: str, limit: int) -> List[SyncEvent]` returns sync-enabled events not acked by that peer ordered by `created_at ASC, origin_sequence ASC`; it creates missing `peer_event_state` rows as `pending` for known sync-enabled events.
- `mark_peer_acked(peer_id: str, event_ids: Iterable[str]) -> None` updates `status='acked'`, `acked_at=utc_now_iso()`, clears `last_error`.
- `mark_peer_failed(peer_id: str, event_ids: Iterable[str], error: str) -> None` increments `attempts`, sets `status='failed'`, `last_attempt_at`, and `last_error` truncated to 500 chars.
- `upsert_remote_event(event: SyncEvent) -> bool` inserts a remote event if `event_id` is new; returns `False` for duplicate events.
- `get_status() -> Dict[str, Any]` returns `queued_events`, `acked_events`, `failed_events`, `peer_count`, `oldest_pending_at`, and `db_path`.
- Use logging prefix `offline_sync_queue` and never raise from status methods; write methods may raise so callers can log precisely.

**Acceptance**:

- Creating an `OfflineSyncQueue` against a new path creates all tables and WAL mode without needing Redis or network.
- Calling `record_event` twice for two memories produces monotonically increasing `origin_sequence` values and deterministic event ids.
- A confidential or pii memory is not returned by `get_events_for_peer`.

**Loading state**: N/A.
**Empty state**: `get_status()` returns `queued_events: 0` and `oldest_pending_at: None`.
**Error state**: SQLite write failures raise an exception to the caller; caller logs plain English and does not fail `store_memory` after ChromaDB succeeds.

### `src/memory_server.py` — MODIFY

**Purpose**: Attach local durable sync event recording to every memory create/update/delete path while keeping memory tools available when sync peers are offline.

**Imports**:

- Add `from offline_sync_queue import OfflineSyncQueue` near local imports.

**Exports**:

- Existing `class MemoryStorage` remains unchanged externally.
- Add method `def _init_offline_sync_queue(self) -> None`.
- Add method `def _get_sync_vector_clock(self) -> Dict[str, int]`.
- Add async method `async def _record_sync_event_for_memory(self, *, memory_id: str, operation: str, category: str, content: Optional[str], metadata: Dict[str, Any]) -> None`.

**Implementation directives**:

- In `MemoryStorage.__init__`, after `self.machine_id` is set and config is loaded, call `self._init_offline_sync_queue()`; store instance as `self.offline_sync_queue: Optional[OfflineSyncQueue]`.
- `_init_offline_sync_queue` reads `self.config.get("sync", {}).get("offline_cache", {})`; if `enabled` is absent default to `True`; default path is `data/offline_sync_queue.db` relative to repo root/current working directory, not `/home/generic/...`.
- `_get_sync_vector_clock` must return a dict containing at least `{self.machine_id: current_sequence}` where `current_sequence` comes from the queue if available; if the queue is unavailable, return `{self.machine_id: int(time.time())}`.
- In `store_memory`, after the ChromaDB `collection.add(...)` succeeds and before Redis caching, add metadata keys: `origin_machine`, `sync_operation`, `sync_version`, `updated_at`. For newly created memories, set `origin_machine=self.machine_id`, `sync_operation='upsert'`, `sync_version='offline-v1'`, `updated_at=created_at`.
- Still persist the enriched metadata to ChromaDB. Do not only put sync metadata in SQLite; remote peers need it when merging.
- After ChromaDB succeeds, call `_record_sync_event_for_memory(operation="upsert", ...)`. If this call fails, log `Memory stored locally but offline sync queue failed for <memory_id>: <error>` and still return the `memory_id`.
- In `update_memory`, after collection update/move succeeds and before Redis cache, call `_record_sync_event_for_memory(operation="update", memory_id=..., category=new_category, content=updated_content, metadata=updated_metadata)`.
- In soft delete / recover paths, record `operation="soft_delete"` and `operation="recover"` with the updated metadata. If hard delete exists, record `operation="delete"` only if the old memory metadata had `sync_enabled=true`; the event content should be `None`.
- `_record_sync_event_for_memory` derives `sync_enabled` from `metadata.get("sync_enabled", "true")`, derives `confidentiality_level` from metadata, and lets `OfflineSyncQueue.record_event` enforce local-only restrictions.
- Do not call network I/O from `store_memory`, `update_memory`, delete, or recover; they only write local ChromaDB + SQLite queue + optional Redis cache.
- Preserve all existing MCP tool signatures and result shapes.

**Acceptance**:

- With Redis down and generic unreachable, `store_memory` still returns a memory id and `data/offline_sync_queue.db` contains one sync-enabled event.
- Updating a memory adds an `update` event without reusing the original event id.
- Confidential and pii memories remain visible locally but absent from the outbound queue.

**Loading state**: N/A.
**Empty state**: N/A.
**Error state**: Queue errors are warnings; ChromaDB errors remain fatal exactly as today.

### `src/sync_service.py` — MODIFY

**Purpose**: Convert sync from full ChromaDB snapshot exchange to incremental, idempotent P2P event exchange with offline retries and per-peer checkpoints.

**Imports**:

- Add `from contextlib import asynccontextmanager`
- Add `from offline_sync_queue import OfflineSyncQueue, SyncEvent, sanitize_metadata, utc_now_iso`
- Keep existing FastAPI/httpx/ChromaDB/Redis imports unless unused after refactor.

**Exports**:

- Replace or extend Pydantic models with:
  - `class SyncEventModel(BaseModel)`
  - `class EventSyncRequest(BaseModel)`
  - `class EventSyncResponse(BaseModel)`
  - Existing `app` remains exported.
  - Existing `class MemorySyncService` remains exported.

**Implementation directives**:

- `SyncEventModel` fields: `event_id: str`, `memory_id: str`, `operation: str`, `category: str`, `content: Optional[str] = None`, `metadata: Dict[str, Any] = {}`, `origin_machine: str`, `origin_sequence: int`, `vector_clock: Dict[str, int] = {}`, `created_at: str`, `updated_at: str`, `sync_enabled: bool = True`, `confidentiality_level: str = "normal"`.
- `EventSyncRequest` fields: `machine_id: str`, `events: List[SyncEventModel]`, `vector_clock: Dict[str, int]`, `since: Optional[str] = None`.
- `EventSyncResponse` fields: `status: str`, `machine_id: str`, `accepted_event_ids: List[str]`, `duplicate_event_ids: List[str]`, `rejected_event_ids: List[str]`, `events: List[SyncEventModel]`, `vector_clock: Dict[str, int]`, `queue_status: Dict[str, Any]`.
- Replace startup config hardcode `/home/generic/haivemind-mcp-server/config/config.json` with env-aware resolution: `HAIVEMIND_CONFIG` env var first, then `config/config.json` relative to current working directory, then existing generic path as last fallback. Return a clear startup error if none exist.
- `MemorySyncService.__init__` creates `self.offline_queue = OfflineSyncQueue(path, self.machine_id)` and calls `initialize()`; path must use same `sync.offline_cache.path` as memory server.
- Add `async def sync_events_with_machine(self, target_machine: str, port: int = 8899) -> bool`:
  - Pull at most `config["sync"]["offline_cache"].get("batch_size", 250)` events using `self.offline_queue.get_events_for_peer(target_machine, limit=batch_size)`.
  - POST to `http://{target_machine}:{port}/api/sync/events` with `Authorization: Bearer <token>` and `EventSyncRequest` JSON.
  - On 200, mark `accepted_event_ids + duplicate_event_ids` as acked for that peer, process returned events with `_apply_remote_event`, update checkpoint success, return `True`.
  - On network/HTTP failure, mark attempted event ids failed with the plain-English error and set per-peer backoff; return `False`.
- Add `async def _apply_remote_event(self, event: SyncEventModel) -> Literal["accepted", "duplicate", "rejected"]`:
  - Reject when `event.confidentiality_level in {'confidential','pii'}` or `event.sync_enabled is False`.
  - Call `self.offline_queue.upsert_remote_event(...)`; if duplicate, return `duplicate` but still ensure local ChromaDB has the memory if missing by checking `memory_id`.
  - For `operation in {'upsert','update','recover'}`, call a helper `_upsert_memory_in_chroma(event)`.
  - For `operation in {'delete','soft_delete'}`, call `_apply_delete_in_chroma(event)`.
- `_upsert_memory_in_chroma` must use existing category collection names (`f"{category}_memories"`), sanitize metadata, add `synced_from_machine`, `last_synced_at`, `sync_event_id`; if memory exists compare `(updated_at, event_id)` lexicographically and only update when remote wins.
- `_apply_delete_in_chroma` must not hard-delete by default. For `soft_delete`, update metadata with `deleted_at`, `deleted_by`, `sync_event_id`; for `delete`, add `remote_hard_deleted='true'` and remove document only if `config["sync"]["allow_remote_hard_delete"] is True` (default `False`).
- Keep `/api/sync` temporarily as a compatibility wrapper that converts incoming full memories to synthetic `upsert` events, but mark response with `"compatibility_mode": true`.
- Add `@app.post("/api/sync/events") async def handle_event_sync(sync_request: EventSyncRequest, _: str = Depends(verify_token)) -> EventSyncResponse`.
- Add `@app.get("/api/sync/status") async def get_sync_queue_status()` returning machine id, known machines, vector clock, queue status, and peer checkpoints.
- Update `/api/trigger-sync` to call `sync_events_with_machine` instead of `sync_with_machine`.
- Add a startup background task `asyncio.create_task(sync_service.run_periodic_sync())`; `run_periodic_sync` loops every `sync.sync_interval` seconds, skips peers whose backoff has not expired, and never raises out of the loop.
- Keep WebSocket endpoint only as a notification channel; do not rely on it for durability.
- Do not introduce Redis Streams for the core outbox. Redis may be used for live notifications only because Redis is optional and can be offline in the exact scenario this plan fixes.

**Acceptance**:

- If `generic` is offline for an hour, memories created locally remain queued and `/api/sync/status` reports pending events.
- When a peer returns, `/api/trigger-sync` sends only queued event batches, marks acknowledged events as acked for that peer, and does not resend them on the next trigger.
- Retrying the same event payload twice does not create duplicate ChromaDB memories and returns the event id in `duplicate_event_ids` on the second call.

**Loading state**: N/A.
**Empty state**: `/api/sync/status` returns `queued_events: 0` plus `known_machines` when no pending work exists.
**Error state**: Peer/network errors surface in `peer_checkpoints.last_error`, `peer_event_state.last_error`, and logs; local memory writes continue.

### `config/config.json` — MODIFY

**Purpose**: Add explicit offline cache and P2P sync settings while keeping existing sync settings backward compatible.

**Imports**:

- N/A.

**Exports**:

- N/A.

**Implementation directives**:

- Under existing `sync`, add:
  - `"mode": "p2p-offline-first"`
  - `"allow_remote_hard_delete": false`
  - `"offline_cache": { "enabled": true, "path": "data/offline_sync_queue.db", "batch_size": 250, "max_attempts_before_backoff": 3, "base_backoff_seconds": 30, "max_backoff_seconds": 900, "retain_acked_days": 30 }`
- Keep `enable_remote_sync`, `sync_interval`, `conflict_resolution`, and `discovery` keys unchanged.
- Do not change ChromaDB path in this ticket.

**Acceptance**:

- Existing services still load config if `offline_cache` is missing.
- New services use `data/offline_sync_queue.db` by default on local machines instead of hardcoded generic paths.

**Loading state**: N/A.
**Empty state**: N/A.
**Error state**: Missing `offline_cache` uses defaults; invalid path logs a clear startup error.

### `tests/test_offline_sync_queue.py` — CREATE

**Purpose**: Unit test the SQLite event queue without starting FastAPI, Redis, or ChromaDB.

**Imports**:

- `import sqlite3`
- `from pathlib import Path`
- `from offline_sync_queue import OfflineSyncQueue`

**Exports**:

- `def test_queue_initializes_tables(tmp_path: Path) -> None`
- `def test_record_event_sequences_are_monotonic(tmp_path: Path) -> None`
- `def test_confidential_events_are_not_queued_for_peer(tmp_path: Path) -> None`
- `def test_peer_ack_is_idempotent(tmp_path: Path) -> None`
- `def test_remote_event_upsert_rejects_duplicates(tmp_path: Path) -> None`

**Implementation directives**:

- Use `tmp_path / "sync.db"` for all tests.
- Do not import `memory_server.py`; this test file must stay fast and isolated.
- Assert table names by querying `sqlite_master`.
- Assert sequences `[1, 2]` for two local events from the same machine.
- Assert `get_events_for_peer("generic", 100)` excludes confidentiality levels `confidential` and `pii`.
- Calling `mark_peer_acked` twice with the same event id must not raise and must leave status `acked`.

**Acceptance**:

- `pytest tests/test_offline_sync_queue.py` passes without Redis, Tailscale, or ChromaDB.

**Loading state**: N/A.
**Empty state**: Empty queue test asserts zero pending events.
**Error state**: Duplicate remote events return `False`, not an exception.

### `tests/test_event_sync_service.py` — CREATE

**Purpose**: Test event-level sync merge and idempotency with a temporary ChromaDB path and FastAPI test client or direct service calls.

**Imports**:

- `from pathlib import Path`
- `import pytest`
- `from sync_service import MemorySyncService, SyncEventModel`

**Exports**:

- `def test_apply_remote_upsert_is_idempotent(tmp_path: Path) -> None`
- `def test_remote_confidential_event_is_rejected(tmp_path: Path) -> None`
- `def test_newer_update_wins_by_updated_at_then_event_id(tmp_path: Path) -> None`
- `def test_soft_delete_marks_metadata_not_hard_delete(tmp_path: Path) -> None`

**Implementation directives**:

- Build a minimal config dict with `storage.chromadb.path = str(tmp_path / "chroma")`, memory categories `['project','global','agent']`, and `sync.offline_cache.path = str(tmp_path / "sync.db")`.
- Use direct `MemorySyncService(config)` calls; do not require Uvicorn.
- For idempotency: apply the same `SyncEventModel` twice and assert first result `accepted`, second `duplicate`, and Chroma collection has exactly one id.
- For conflict: create local memory with `updated_at='2026-05-10T10:00:00+00:00'`; remote older event must not overwrite; newer event must overwrite.
- For soft delete: assert document metadata contains `deleted_at`, not that the id disappears.

**Acceptance**:

- Tests pass locally with only Python deps from `requirements.txt`.

**Loading state**: N/A.
**Empty state**: N/A.
**Error state**: Rejected confidential event does not create a collection document.

### `docs/OFFLINE_P2P_SYNC.md` — CREATE

**Purpose**: Document operational behavior, failure recovery, and manual commands for agents when generic or any peer is offline.

**Imports**:

- N/A.

**Exports**:

- N/A.

**Implementation directives**:

- Include sections: `Overview`, `What happens when generic is offline`, `Local files`, `Manual status`, `Manual sync trigger`, `Conflict rules`, `Confidentiality rules`, `Recovery / compaction`.
- Document commands:
  - `curl http://localhost:8899/api/sync/status`
  - `curl -X POST http://localhost:8899/api/trigger-sync -H "Authorization: Bearer your-api-token"`
  - `sqlite3 data/offline_sync_queue.db "select status, count(*) from peer_event_state group by status;"`
- State clearly: `confidential` and `pii` memories never leave the local machine.
- State clearly: Redis outage affects live notifications/agent roster only, not durable memory storage or offline queue.

**Acceptance**:

- A new operator can determine whether memories are queued, failed, or synced without reading source code.

**Loading state**: N/A.
**Empty state**: Include copy: `No queued events means this machine has nothing new to send.`
**Error state**: Include plain-English interpretation of `last_error` and backoff.

## Data flow

1. Agent calls MCP `store_memory` on any machine.
2. `MemoryStorage.store_memory` writes to local ChromaDB first.
3. If memory is sync-eligible, `MemoryStorage` records a durable SQLite `sync_events` row in `data/offline_sync_queue.db` with operation `upsert` and a machine-local sequence number.
4. The MCP call returns immediately; it does not wait for generic, Redis, WebSocket, or any peer.
5. `sync_service.run_periodic_sync` discovers peers from Tailscale/config and sends pending events via `/api/sync/events` in bounded batches.
6. Receiving peer validates confidentiality, upserts event into its own SQLite journal for idempotency, applies event to local ChromaDB if remote wins, and returns accepted/duplicate/rejected ids plus its pending events.
7. Sender marks accepted/duplicate event ids acked for that peer and keeps failed events pending with exponential backoff.
8. When generic returns, it is just another peer: every machine pushes pending events and pulls generic's events until checkpoints are current.

Server vs client split: all work is backend Python. No Next.js/React UI is created in this ticket. If a later UI status panel is planned, it must follow Lance's design primer: dark default, `bg-zinc-950`, `text-zinc-100`, `border-zinc-800/60`, `text-sm`, `rounded-md`, `focus-visible:ring-2 focus-visible:ring-emerald-500/50`, shadcn/ui components, Lucide icons only, no emoji.

## Test plan

- Manual smoke: Start only local MCP memory server with Redis stopped; call `store_memory`; verify memory id returns and `sqlite3 data/offline_sync_queue.db 'select count(*) from sync_events;'` increments.
- Manual smoke: Start two local sync services with different temp configs/ports; create one memory on peer A; call A `/api/trigger-sync`; verify peer B can search/retrieve the memory from ChromaDB.
- Manual smoke: Send the same `/api/sync/events` payload twice to peer B; verify the second response lists the event id in `duplicate_event_ids` and ChromaDB has one document.
- Mobile (375px): N/A because no UI is added.
- Keyboard: N/A because no UI is added.
- Automated: `pytest tests/test_offline_sync_queue.py tests/test_event_sync_service.py`.
- Regression: Run existing memory tests that do not require live generic: `pytest tests/test_enhanced_memory.py tests/test_basic_deletion.py tests/test_deletion_lifecycle.py`.

## Recommended executor

**Primary**: `qwen/qwen3-next-80b` (alias `qwen-next`)
**Backup**: `qwen3.6-35b-a3b-turboquant-mlx` (alias `qwen`)
**Reasoning**: This is backend architecture + consistency semantics with careful repo integration, so use the flagship reasoning model.
**Warm command**: `lms-warm qwen/qwen3-next-80b "$(cat plans/offline-p2p-memory-sync.md)"` — pre-load and prime cache with the plan as the system prompt.

## Open questions

1. Should peer auth continue using the current static bearer token for this ticket, or should per-machine JWTs be required before enabling sync on production machines?
2. Should generic receive all non-confidential memories from personal machines, or should the default `sync_with_groups: ['personal']` continue to limit which peers get which memories?
3. Should remote hard deletes ever propagate, or should all deletes across peers remain soft-delete tombstones forever?

## ChatGPT 5.5 meta-prompt

```
ROLE: You are a senior staff engineer planning an implementation. You will produce a Qwen-ready spec, not prose.

REQUIRED RESEARCH (do this BEFORE writing the plan, do NOT skip):
1. Web-search for the latest stable versions of every library you intend to use. Cite version numbers.
2. Web-search 3 reference implementations of similar UIs from these companies: Linear, Vercel, Stripe. Quote 1 design choice from each that you'll borrow.
3. If the task involves a library you haven't used in 6 months, fetch its current docs page and quote the API signature you'll call.
4. List the 2 most likely failure modes and how the spec mitigates each.

FORMAT:
- Output the plan in EXACTLY this Markdown structure:
  # Plan: <slug>
  Task / Scope / Stack / References / Files / Data flow / Test plan / Open questions
- Each file gets a section with: Purpose, Imports (exact lines), Exports (exact signatures), Implementation directives (bullet-level explicit, with Tailwind classes / shadcn components / Lucide icons named), Acceptance criteria, Loading/Empty/Error states.
- No vague verbs. "Use a card" → "Use shadcn `<Card>` with `border-zinc-800/60` and `p-4`".
- TypeScript strict. No `any`. Explicit return types.
- Stack: Next.js 15 / React 19 / Tailwind v4 / shadcn/ui / Lucide. Do not propose anything else without justification.

DESIGN OPINION: target Linear / Vercel / Apple aesthetic. Dark by default. Muted neutrals + ONE accent. No emoji in product UI. Density like Linear, not Salesforce. ≤6 colors per page.

REJECT if your output:
- Contains "use a [generic component]" without exact library + className
- Skips loading/empty/error states
- Recommends a library you didn't research current version for
- Contains the word "robust" or "leverage"
```
