# Offline-First P2P Memory Sync for hAIveMind

## Overview

hAIveMind now uses an **offline-first** sync model. Each agent/machine stores memories locally in ChromaDB and records every write as a **persistent event** in an SQLite outbox (`data/offline_sync_queue.db`). When peers come online, they exchange these events in bounded batches rather than full collection snapshots.

**Key principle:** local memory writes never block on network I/O. The offline queue is a durable journal that retries automatically.

## What happens when generic is offline?

| Scenario              | Behavior                                                                                   |
| --------------------- | ------------------------------------------------------------------------------------------ |
| `store_memory` called | Writes to local ChromaDB + SQLite queue. Returns immediately.                              |
| Redis down            | Notifications/agent roster fail, but ChromaDB storage still works. Queue persists locally. |
| All peers offline     | Events queue up in SQLite. `/api/sync/status` shows pending count.                         |
| A peer returns        | Periodic sync detects it and pushes queued events. Pulls peer's events in response.        |

## Local files

| File                         | Purpose                                   |
| ---------------------------- | ----------------------------------------- |
| `data/offline_sync_queue.db` | SQLite event journal (WAL mode)           |
| `<chromadb_path>/`           | Local ChromaDB collections (per-category) |

## Manual commands

### Check queue status

```bash
curl http://localhost:8899/api/sync/status
```

Returns:

- `queued_events` — pending outbound events for all peers
- `acked_events` — successfully delivered events
- `failed_events` — events that failed delivery
- `peer_count` — number of peers tracked

### Trigger sync with all known machines

```bash
curl -X POST http://localhost:8899/api/trigger-sync \
  -H "Authorization: Bearer your-api-token"
```

### Inspect SQLite queue directly

```bash
# Per-status counts from peer_event_state table
sqlite3 data/offline_sync_queue.db \
  "SELECT status, count(*) FROM peer_event_state GROUP BY status;"

# Oldest pending event timestamp
sqlite3 data/offline_sync_queue.db \
  "SELECT MIN(created_at) FROM sync_events WHERE event_id IN (SELECT event_id FROM peer_event_state WHERE status='pending');"

# Failed events with errors
sqlite3 data/offline_sync_queue.db \
  "SELECT event_id, last_error FROM peer_event_state WHERE status='failed' LIMIT 10;"

# Peer checkpoints
sqlite3 data/offline_sync_queue.db \
  "SELECT peer_id, last_success_at, backoff_until FROM peer_checkpoints;"

# Total events in queue
sqlite3 data/offline_sync_queue.db \
  "SELECT COUNT(*) FROM sync_events;"

# Events for a specific peer
sqlite3 data/offline_sync_queue.db \
  "SELECT event_id, operation, memory_id FROM sync_events WHERE event_id IN (SELECT event_id FROM peer_event_state WHERE peer_id='generic' AND status='pending') ORDER BY created_at;"
```

## Conflict rules

### Merge strategy: timestamp + event_id lexicographic comparison

When the same `memory_id` has events from multiple machines, the remote event wins if:

1. Its `updated_at` is lexicographically greater than local's, AND
2. If timestamps are equal, the event with the lexicographically larger `event_id` wins

This is a **last-writer-wins** strategy with event IDs as tiebreaker. Memory operations don't use CRDTs — conflicts are decided by time + deterministic ID.

### No rollback on conflict

Conflicts are resolved at merge time with no automatic rollback. The winning event's content replaces the existing ChromaDB document, and its provenance metadata (`synced_from_machine`, `last_synced_at`) is updated.

## Confidentiality rules

| Level          | Outbound queue?                                  | Merged into peer ChromaDB? |
| -------------- | ------------------------------------------------ | -------------------------- |
| `normal`       | Yes                                              | Yes                        |
| `internal`     | No sync to external machines (per sharing rules) | N/A                        |
| `confidential` | **Never** — filtered at queue layer              | **Rejected on receive**    |
| `pii`          | **Never** — filtered at queue layer              | **Rejected on receive**    |

Confidential and PII memories remain fully available locally but are never written to the outbound queue, never sent over the network, and rejected if received from a peer.

## Recovery / compaction

### Acked event retention

Acknowledged events are retained for `retain_acked_days` (default: 30 days) in the SQLite database. There is no automatic compaction — events simply accumulate. For long-running deployments, you can manually clean old acked events:

```bash
sqlite3 data/offline_sync_queue.db "DELETE FROM peer_event_state WHERE acked_at < datetime('now', '-30 days');"
sqlite3 data/offline_sync_queue.db "DELETE FROM sync_events WHERE event_id NOT IN (SELECT DISTINCT event_id FROM peer_event_state);"
```

### Backoff behavior

When a peer's events fail repeatedly, the sync service sets a `backoff_until` timestamp in `peer_checkpoints`. Subsequent periodic sync skips that peer until the backoff expires. Backoff values are stored as ISO timestamps and grow with repeated failures (configurable via `offline_cache.base_backoff_seconds` and `max_backoff_seconds`).

To clear backoff for a specific peer:

```bash
sqlite3 data/offline_sync_queue.db \
  "UPDATE peer_checkpoints SET backoff_until = NULL WHERE peer_id = 'problematic-peer';"
```

### Common issues

| Symptom                                | Likely cause                                    | Fix                                                                                     |
| -------------------------------------- | ----------------------------------------------- | --------------------------------------------------------------------------------------- |
| `queued_events` keeps growing          | Peer unreachable or returning errors            | Check peer connectivity, verify `/api/sync/events` returns 200                          |
| `failed_events` high count             | Peer returning non-200 status or network errors | Check peer logs, verify auth token matches                                              |
| Peer never appears in `known_machines` | Tailscale discovery not working                 | Verify tailscale status on both machines, check `discovery.tailscale_enabled` in config |
| Memory loss after restart              | ChromaDB path changed between runs              | Ensure `storage.chromadb.path` is consistent across restarts                            |
