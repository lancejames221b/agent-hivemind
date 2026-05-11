# P2P Offline-First Sync Solidification Task

Use this prompt with the local Qwen executor. It is intentionally explicit and bounded so the model does not redesign the feature.

## GitHub Issue Tracker

Repository: `lancejames221b/agent-hivemind`

Use these issues as the execution ledger. The local model should work in order, comment progress and exact verification output on each issue, then move to the next issue.

| Order | Issue | Scope | Depends On |
| --- | --- | --- | --- |
| 1 | [#14 Fix sync service import and runtime blockers](https://github.com/lancejames221b/agent-hivemind/issues/14) | Import modes, `sys`, `/api/sync` missing method, remove dead pasted code | None |
| 2 | [#15 Clean duplicate sync service method blocks](https://github.com/lancejames221b/agent-hivemind/issues/15) | Remove duplicate definitions and malformed stray method | #14 |
| 3 | [#16 Fix ChromaDB event merge semantics](https://github.com/lancejames221b/agent-hivemind/issues/16) | Existing-ID update, older skip, timestamp/event ID tie-break | #14, #15 |
| 4 | [#17 Add acknowledgement loop for returned P2P events](https://github.com/lancejames221b/agent-hivemind/issues/17) | `acked_event_ids` request field and second lightweight ack POST | #14, #15 |
| 5 | [#18 Harden sync bearer token authentication](https://github.com/lancejames221b/agent-hivemind/issues/18) | Config/env token and `secrets.compare_digest` | #14 |
| 6 | [#19 Align P2P sync documentation and ports](https://github.com/lancejames221b/agent-hivemind/issues/19) | Port `8899`, HTTP over Tailscale wording, docs consistency | Code fixes preferred first |
| 7 | [#20 Commit targeted P2P sync tests and verification](https://github.com/lancejames221b/agent-hivemind/issues/20) | Include/adjust tests and paste final verification output | #14-#19 |

## Issue Update Workflow For Local Model

For each issue:

1. Read the linked issue body.
2. Implement only that issue's scope.
3. Run the issue-specific acceptance checks before moving on.
4. Comment progress and exact test results with `gh issue comment`.
5. Do not close issues unless the main session explicitly asks. Leave closure to the reviewer after verification.

Suggested comment format:

```bash
gh issue comment <issue-number> --body "$(cat <<'EOF'
## Progress
- <files changed>
- <behavior fixed>

## Verification
```bash
<command>
```
Result: <exact result>

## Remaining Risk
- <none or specific risk>
EOF
)"
```

When finished with all issues, comment on #20 with the full verification transcript and stop. Do not commit.

```text
You are editing /home/yari/Dev/haivemind.

Goal:
Make the P2P offline-first memory sync feature production-solid with minimal, surgical fixes.

Do not redesign the architecture. Do not introduce ZeroMQ. Do not add new external dependencies. Preserve existing public endpoints and behavior unless a bug requires a compatibility-safe change. Do not touch unrelated files. Do not commit.

Context:
A previous implementation added:
- src/offline_sync_queue.py
- src/sync_service.py P2P event sync support
- src/memory_server.py sync event recording
- README_P2P_SYNC.md
- config/config.json sync.offline_cache config

But the committed code has real blockers:
- src/sync_service.py imports offline_sync_queue as a top-level module, which breaks package imports.
- src/sync_service.py has duplicate methods for _apply_remote_event, _ensure_chroma_has_memory, _upsert_memory_in_chroma, _apply_delete_in_chroma, _update_peer_checkpoint, _mark_peer_failed_batch.
- src/sync_service.py has malformed stray code: `async     def _update_peer_checkpoint`.
- /api/sync calls _get_local_memories_for_sync, but the real method was accidentally removed/pasted inside _apply_delete_in_chroma's exception block.
- _upsert_memory_in_chroma uses collection.add even when the memory already exists, which will fail on duplicate ChromaDB IDs.
- Events returned by /api/sync/events are not acknowledged back to the peer, so they can be resent forever.
- Auth is hardcoded to `your-api-token`.
- README_P2P_SYNC.md uses port 8080, but config uses 8899.
- Existing tests are untracked and need to be included if valid:
  - tests/test_offline_sync_queue.py
  - tests/test_event_sync_service.py

Files to inspect first:
- src/sync_service.py
- src/offline_sync_queue.py
- src/memory_server.py
- README_P2P_SYNC.md
- docs/OFFLINE_P2P_SYNC.md
- tests/test_offline_sync_queue.py
- tests/test_event_sync_service.py
- config/config.json

Implementation tasks:

1. Fix src/sync_service.py imports
- Make offline_sync_queue import work both ways:
  - `from src.sync_service import MemorySyncService`
  - `python src/sync_service.py`
- Use this pattern:
  ```python
  try:
      from .offline_sync_queue import (
          OfflineSyncQueue,
          SyncEvent as _OfflineSyncEvent,
          sanitize_metadata,
          utc_now_iso,
      )
  except ImportError:
      from offline_sync_queue import (
          OfflineSyncQueue,
          SyncEvent as _OfflineSyncEvent,
          sanitize_metadata,
          utc_now_iso,
      )
  ```
- Add `import sys` if main() uses `sys.exit`.

2. Clean duplicate method blocks in src/sync_service.py
- Keep only one implementation each for:
  - run_periodic_sync
  - sync_events_with_machine
  - _apply_remote_event
  - _ensure_chroma_has_memory
  - _upsert_memory_in_chroma
  - _apply_delete_in_chroma
  - _get_local_memories_for_sync
  - _process_sync_response
  - _merge_remote_memories
  - _update_peer_checkpoint
  - _mark_peer_failed_batch
- Remove the pasted legacy full-sync code currently inside `_apply_delete_in_chroma`'s exception block.
- Remove the malformed stray `async     def _update_peer_checkpoint`.
- Keep the final file readable and linear.

3. Restore legacy /api/sync compatibility
- `/api/sync` must not crash.
- Restore `_get_local_memories_for_sync` as a real `MemorySyncService` method.
- Minimal acceptable behavior:
  - Return `[]` if event-based sync is enabled and legacy snapshot sync is intentionally disabled.
  - Or preserve the old full-snapshot export if it is already clean and easy to keep.
- Prefer minimal compatibility:
  ```python
  async def _get_local_memories_for_sync(self) -> List[Dict[str, Any]]:
      return []
  ```
- Do not leave dead code embedded inside unrelated exception handlers.

4. Fix ChromaDB upsert/update behavior
- In `_upsert_memory_in_chroma`:
  - If no existing document exists, use `collection.add`.
  - If existing document exists and remote event wins, use `collection.update`, not `collection.add`.
  - If remote event loses, return without changing ChromaDB.
- Conflict rule:
  - Compare remote updated timestamp to local updated timestamp.
  - If remote timestamp is newer, remote wins.
  - If timestamps are equal, compare event IDs lexicographically and let the larger event ID win.
  - Store the winning event ID in metadata as `sync_event_id`.
- Be careful with metadata:
  - Always pass sanitized scalar metadata via `sanitize_metadata`.
  - Preserve provenance metadata:
    - `synced_from_machine`
    - `last_synced_at`
    - `sync_event_id`

5. Fix event acknowledgement loop
- The current `/api/sync/events` returns pull events to the caller, but the caller does not ack those returned events on the peer.
- Minimal robust approach:
  - Add `acked_event_ids: List[str] = []` to `EventSyncRequest`.
  - In `sync_events_with_machine`, when sending to a peer, include any ack IDs for peer-returned events after applying them. If simpler, do it in a second POST:
    - First POST sends local events.
    - Apply response.events locally.
    - Then call `self.offline_queue.mark_peer_acked(target_machine, [event.event_id for successfully applied response.events])`
- Important distinction:
  - `mark_peer_acked(peer_id, event_ids)` should be called on the machine that owns the local queue containing those event IDs.
  - When this machine receives remote events and stores them in its own queue, do not mark the sender's original queue acked unless the ack is sent back to that sender.
- Preferred minimal protocol change:
  - Add `acked_event_ids` to `EventSyncRequest`.
  - In `handle_event_sync`, before processing incoming events:
    - If `sync_service.offline_queue` exists and `sync_request.acked_event_ids` is non-empty, call `mark_peer_acked(sync_request.machine_id, sync_request.acked_event_ids)`.
  - In `sync_events_with_machine`:
    - First request sends local pending events with empty `acked_event_ids`.
    - Apply `resp.events`.
    - For every response event applied as accepted or duplicate, send a second lightweight request to the same endpoint with:
      - `events=[]`
      - `acked_event_ids=[those response event ids]`
  - Keep this simple. Do not build complex session state.

6. Harden auth
- Replace hardcoded token comparison with config/env lookup and constant-time comparison.
- Add:
  ```python
  import secrets
  ```
- Implement:
  ```python
  def _expected_token() -> str:
      if os.environ.get("HAIVEMIND_SYNC_TOKEN"):
          return os.environ["HAIVEMIND_SYNC_TOKEN"]
      return config.get("sync", {}).get("token", "your-api-token")
  ```
- In verify_token:
  ```python
  return secrets.compare_digest(credentials.credentials, _expected_token())
  ```
- Preserve fallback dev token to avoid breaking local tests.

7. Fix README_P2P_SYNC.md
- Replace all `localhost:8080` sync-service examples with `localhost:8899`.
- Replace claims of HTTPS with accurate wording:
  - "HTTP over Tailscale by default"
  - "Use HTTPS only when TLS/reverse proxy is configured"
- Keep docs practical and short.
- If docs/OFFLINE_P2P_SYNC.md exists and is better, either:
  - Align both docs, or
  - Leave README_P2P_SYNC.md as overview and docs/OFFLINE_P2P_SYNC.md as operator runbook.
- Do not claim ZeroMQ exists.

8. Include tests
- If tests/test_offline_sync_queue.py and tests/test_event_sync_service.py exist, keep/include them.
- Add or adjust tests for:
  - Package import mode:
    - `from src.sync_service import MemorySyncService`
  - Script-style import mode:
    - `PYTHONPATH=/home/yari/Dev/haivemind/src python3 -c "from sync_service import MemorySyncService"`
  - Remote update replaces existing ChromaDB doc instead of calling add on duplicate ID.
  - Older remote event is skipped.
  - Equal timestamp tie-break uses event_id.
  - Confidential/PII event is rejected and not applied.
  - `/api/sync` compatibility does not call a missing method.
- Keep tests focused and avoid requiring Redis, Tailscale, or live network.

Verification commands to run:
```bash
python3 -m py_compile src/offline_sync_queue.py src/sync_service.py src/memory_server.py
PYTHONPATH=/home/yari/Dev/haivemind python3 -c "from src.sync_service import MemorySyncService; print('package import ok')"
PYTHONPATH=/home/yari/Dev/haivemind/src python3 -c "from sync_service import MemorySyncService; print('script import ok')"
pytest tests/test_offline_sync_queue.py tests/test_event_sync_service.py -q
```

If pytest fails because of missing optional services like Redis, do not mock the world broadly. Make the affected tests use temp paths and direct component calls only.

Expected output:
- A clean diff with minimal changes.
- No unrelated file changes.
- No commit.
- Report:
  - Files changed
  - Exact verification commands run
  - Exact results
  - Remaining risks, if any

Issue tracking:
- Work issues #14 through #20 in order.
- Comment exact progress and verification output on the active issue before moving to the next issue.
- Do not close issues.
- Stop after #20 verification and report back.

Important:
- Do not use `git reset`, `git checkout`, or any destructive git command.
- Do not modify unrelated dirty files.
- Do not stage or commit.
- Do not change the transport design.
```

After Qwen finishes, run a review pass in the main session before committing.
