# P2P Offline-First Memory Sync

## Overview

The hAIveMind P2P offline-first sync enables memory synchronization across multiple machines without requiring a central server. Memories are synced directly between peers using a durable SQLite event queue.

## Key Features

- **Offline-First**: Memories are journaled locally in SQLite when peers are unreachable
- **P2P Sync**: Direct machine-to-machine synchronization over HTTP/S
- **Confidentiality Protection**: `confidential` and `pii` memories never leave the local machine
- **Idempotent Events**: Duplicate events are safely ignored
- **Exponential Backoff**: Automatic retry with increasing delays for failed syncs
- **Vector Clocks**: Resolves conflicts using hybrid logical clocks

## Architecture

### Data Flow
```
Memory Operation → Offline Sync Queue (SQLite) → HTTP/S Event → Peer's Sync Service → ChromaDB
```

### Components

- `src/offline_sync_queue.py`: Durable SQLite event journal with deterministic IDs
- `src/sync_service.py`: HTTP/S service to handle P2P event sync and status
- `src/memory_server.py`: Records all memory operations to the offline queue

### Event IDs
Deterministic format: `<machine_id>:<sequence>:<operation>:<memory_id>`

## Configuration

Edit `config/config.json`:

```json
{
  "sync": {
    "mode": "p2p-offline-first",
    "allow_remote_hard_delete": false,
    "offline_cache": {
      "enabled": true,
      "path": "data/offline_sync_queue.db",
      "batch_size": 250,
      "max_attempts": 3,
      "base_backoff_seconds": 5,
      "max_backoff_seconds": 900,
      "retain_acked_days": 7
    }
  }
}
```

## Usage

### Starting the Service
```bash
cd /home/yari/Dev/haivemind
python3 src/sync_service.py
```

### Manual Sync Trigger
```bash
curl -X POST http://localhost:8899/api/trigger-sync \
  -H "Authorization: Bearer your-api-token"
```

### Check Sync Status
```bash
curl http://localhost:8899/api/sync/status \
  -H "Authorization: Bearer your-api-token"
```

### Peer Discovery
Machines automatically discover each other via Tailscale hostname resolution.

## Security

- All sync traffic is HTTP over Tailscale by default. Use HTTPS only when a TLS reverse proxy is configured, with bearer token authentication.
- Confidentiality levels are enforced at the queue layer
- No secrets are sent in event payloads

## Monitoring

View sync stats:
```bash
curl http://localhost:8899/api/sync/status \
  -H "Authorization: Bearer your-api-token"
```

The response includes:
- Queue status (pending events)
- Peer checkpoints (last sync time, backoff state)
- Vector clock (synchronization state across peers)

## Troubleshooting

### Peer Not Syncing
1. Check if both machines can reach each other via Tailscale:
   ```bash
   tailscale status --json
   ```
2. Verify the `HAIVEMIND_CONFIG` environment variable points to correct config
3. Check offline queue health:
   ```bash
   sqlite3 data/offline_sync_queue.db "SELECT * FROM peer_checkpoints;"
   ```

### Conflicts
Conflicts are resolved by timestamp: the event with the latest `updated_at` wins.

## Advanced

### Manual Event Inspection
View event queue:
```bash
sqlite3 data/offline_sync_queue.db "SELECT * FROM sync_events LIMIT 10;"
```

### Backoff Management
If a peer fails repeatedly, it enters backoff. To force retry:
```bash
curl -X POST http://localhost:8899/api/trigger-sync \
  -H "Authorization: Bearer your-api-token"
```

### Data Retention
- Acked events are retained for 7 days (configurable)
- Failed events are purged after max_attempts

## Compatibility

- Works with existing `POST /api/sync` endpoint (legacy full-snapshot mode)
- Uses existing ChromaDB storage

## Security Note

**Never disable `allow_remote_hard_delete` unless you understand the implications. Hard deletes are irreversible and may cause data loss if peer sync is not properly configured.**

## Credits

Built for Lance James, CTO of Unit 221B. This feature enables secure, resilient memory sync across distributed AI agents.