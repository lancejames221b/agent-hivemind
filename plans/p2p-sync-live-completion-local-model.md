# P2P Sync Live Completion Plan for Local Model

Use this prompt with the local model to finish the remaining work after local unit/integration solidification.

Repository: `/home/yari/Dev/haivemind`

## Goal

Prove the offline-first P2P memory sync works against a real peer over Tailscale, capture exact evidence, update the issue ledger, and leave the repo in a reviewer-ready state.

Current peer guidance:

- Use `gamez` as the first-choice peer while generic Linux is down.
- Do not use `generic` until it is reachable again.
- If `gamez` is unreachable or lacks the repo, stop with exact SSH/Tailscale evidence and ask for the next peer.

Current local baseline to verify fresh before starting live work:

```bash
python3 -m py_compile src/offline_sync_queue.py src/sync_service.py src/memory_server.py
PYTHONPATH=/home/yari/Dev/haivemind python3 -c "from src.sync_service import MemorySyncService; print('package import ok')"
PYTHONPATH=/home/yari/Dev/haivemind/src python3 -c "from sync_service import MemorySyncService; print('script import ok')"
pytest tests/test_offline_sync_queue.py tests/test_event_sync_service.py -q
```

Expected current local result: `42 passed` with only known deprecation warnings.

## Hard Rules

- Do not redesign the sync architecture.
- Do not introduce ZeroMQ or new dependencies.
- Do not perform full snapshot sync as the primary verification path.
- Do not use destructive git commands: no `git reset`, no `git checkout`, no broad cleanup.
- Do not commit unless the main session explicitly asks.
- Do not claim live sync works unless a real peer round trip is verified with command output.
- If peer connectivity is unavailable, stop with exact failure evidence and do not fake completion.
- Confidential/PII memories must never sync.
- Use isolated temporary ChromaDB and SQLite queue paths for live smoke tests unless explicitly told to test production data.

## Story / Task Sequence

| Order | Story               | Task                                                | Can Parallelize | Verification                                                   |
| ----- | ------------------- | --------------------------------------------------- | --------------- | -------------------------------------------------------------- |
| 1     | Local readiness     | Re-run local compile/import/tests                   | No              | All baseline commands pass                                     |
| 2a    | Peer readiness      | Verify Tailscale + SSH reachability                 | Yes with 2b     | `tailscale status`, `ssh`, port checks                         |
| 2b    | Test isolation      | Create temp configs on both machines                | Yes with 2a     | Config JSON paths printed and validated                        |
| 3     | Service startup     | Start sync service on peer, optionally local        | No              | `/api/sync/status` returns 200                                 |
| 4     | Push sync           | Local queued event reaches peer ChromaDB            | No              | Peer ChromaDB contains marker memory                           |
| 5     | Pull + ack loop     | Peer queued event is pulled and acked by local      | No              | Local ChromaDB has peer marker; peer queue marks event `acked` |
| 6     | Security smoke      | Remote confidential event is rejected               | No              | Receiver has no confidential marker                            |
| 7     | Cleanup/report      | Stop temp services, preserve logs, update issue #20 | No              | Final transcript attached                                      |
| 8     | hAIveMind awareness | Store/broadcast final result if MCP works           | After 7         | Memory stored or MCP failure reported                          |

## Required Variables

Set these explicitly before executing commands:

```bash
export REPO=/home/yari/Dev/haivemind
export PEER=gamez                           # first choice while generic Linux is down
export TOKEN="p2p-live-test-$(date +%s)"
export RUN_ID="p2p-live-$(date +%Y%m%d-%H%M%S)"
export LOCAL_TMP="/tmp/haivemind-${RUN_ID}-local"
export PEER_TMP="/tmp/haivemind-${RUN_ID}-peer"
export PEER_REPO=<peer-repo-path>           # discover below; do not assume generic paths on gamez
```

If `PEER_REPO` is unknown, find it:

```bash
ssh "$PEER" 'for p in /home/yari/Dev/haivemind /home/gamez/Dev/haivemind /home/gamez/dev/haivemind /home/generic/dev/haivemind/haivemind-mcp-server /home/lj/dev/haivemind/haivemind-mcp-server; do [ -d "$p/.git" ] && echo "$p"; done'
```

Stop if no peer repo exists.

## Phase 1 — Local Readiness

Run exactly:

```bash
cd "$REPO"
python3 -m py_compile src/offline_sync_queue.py src/sync_service.py src/memory_server.py
PYTHONPATH="$REPO" python3 -c "from src.sync_service import MemorySyncService; print('package import ok')"
PYTHONPATH="$REPO/src" python3 -c "from sync_service import MemorySyncService; print('script import ok')"
pytest tests/test_offline_sync_queue.py tests/test_event_sync_service.py -q
```

If any command fails, fix local regressions before moving on.

## Phase 2 — Peer Reachability

Verify Tailscale and SSH:

```bash
tailscale status | grep -i "$PEER" || true
ping -c 2 "$PEER"
ssh -o BatchMode=yes -o ConnectTimeout=10 "$PEER" 'hostname; pwd; python3 --version'
```

Stop if SSH or basic hostname reachability fails.

Check port availability on peer before starting service:

```bash
ssh "$PEER" 'ss -ltnp | grep :8899 || true'
```

If port 8899 is already used by a production service, do **not** kill it. Use a different port for the live test, e.g. `8898`, and pass that port explicitly to `sync_events_with_machine(peer, port=8898)`. Document the port.

## Phase 3 — Create Isolated Temp Configs

Create local temp config:

```bash
cd "$REPO"
mkdir -p "$LOCAL_TMP"
python3 - <<'PY'
import json, os
from pathlib import Path
repo = Path(os.environ['REPO'])
out = Path(os.environ['LOCAL_TMP']) / 'config.json'
cfg = json.loads((repo / 'config/config.json').read_text())
cfg.setdefault('sync', {})['token'] = os.environ['TOKEN']
cfg['sync'].setdefault('offline_cache', {})['enabled'] = True
cfg['sync']['offline_cache']['path'] = str(Path(os.environ['LOCAL_TMP']) / 'offline_sync_queue.db')
cfg['sync']['offline_cache']['batch_size'] = 25
cfg['sync']['allow_remote_hard_delete'] = False
cfg['sync'].setdefault('discovery', {})['tailscale_enabled'] = False
cfg.setdefault('storage', {}).setdefault('chromadb', {})['path'] = str(Path(os.environ['LOCAL_TMP']) / 'chromadb')
out.write_text(json.dumps(cfg, indent=2))
print(out)
PY
```

Create peer temp config:

```bash
ssh "$PEER" "mkdir -p '$PEER_TMP'"
scp "$LOCAL_TMP/config.json" "$PEER:$PEER_TMP/config.json"
ssh "$PEER" "python3 - <<'PY'
import json, os
from pathlib import Path
path = Path('$PEER_TMP/config.json')
cfg = json.loads(path.read_text())
cfg['sync']['offline_cache']['path'] = '$PEER_TMP/offline_sync_queue.db'
cfg['storage']['chromadb']['path'] = '$PEER_TMP/chromadb'
path.write_text(json.dumps(cfg, indent=2))
print(path)
PY"
```

Validate both configs:

```bash
python3 -m json.tool "$LOCAL_TMP/config.json" >/dev/null
ssh "$PEER" "python3 -m json.tool '$PEER_TMP/config.json' >/dev/null && echo peer-config-ok"
```

## Phase 4 — Start Peer Sync Service

Start the peer service against the isolated peer config. Keep logs under the temp directory.

```bash
ssh "$PEER" "cd '$PEER_REPO' && \
  HAIVEMIND_CONFIG='$PEER_TMP/config.json' \
  HAIVEMIND_SYNC_TOKEN='$TOKEN' \
  nohup python3 src/sync_service.py > '$PEER_TMP/sync_service.log' 2>&1 & \
  echo \$! > '$PEER_TMP/sync_service.pid'"
```

Wait and verify:

```bash
sleep 3
ssh "$PEER" "cat '$PEER_TMP/sync_service.pid'; tail -50 '$PEER_TMP/sync_service.log'"
curl -sf "http://$PEER:8899/api/sync/status" | python3 -m json.tool
```

If the service fails to start, inspect `sync_service.log`, fix only the blocking issue, and rerun local verification.

## Phase 5 — Push Event: Local Queue → Peer ChromaDB

Seed one local event and call the real client method `sync_events_with_machine()` against the peer service.

```bash
cd "$REPO"
HAIVEMIND_CONFIG="$LOCAL_TMP/config.json" HAIVEMIND_SYNC_TOKEN="$TOKEN" PYTHONPATH="$REPO" python3 - <<'PY'
import asyncio, json, os
from pathlib import Path
from src.sync_service import MemorySyncService

cfg = json.loads(Path(os.environ['HAIVEMIND_CONFIG']).read_text())
svc = MemorySyncService(cfg)
marker = os.environ['RUN_ID'] + '-push'
evt = svc.offline_queue.record_event(
    memory_id=marker,
    operation='upsert',
    category='project',
    content='live push marker ' + marker,
    metadata={'updated_at': '2026-05-10T10:00:00+00:00', 'test_marker': marker},
    sync_enabled=True,
    confidentiality_level='normal',
    vector_clock={svc.machine_id: 1},
)
print('local_machine_id=' + svc.machine_id)
print('push_event_id=' + evt.event_id)
ok = asyncio.run(svc.sync_events_with_machine(os.environ['PEER'], port=8899))
print('sync_ok=' + str(ok))
assert ok is True
PY
```

Verify the peer ChromaDB has the marker:

```bash
ssh "$PEER" "cd '$PEER_REPO' && HAIVEMIND_CONFIG='$PEER_TMP/config.json' PYTHONPATH='$PEER_REPO' python3 - <<'PY'
import json, os
from pathlib import Path
import chromadb
from chromadb.config import Settings
cfg = json.loads(Path(os.environ['HAIVEMIND_CONFIG']).read_text())
marker = os.environ['RUN_ID'] + '-push'
client = chromadb.PersistentClient(
    path=cfg['storage']['chromadb']['path'],
    settings=Settings(anonymized_telemetry=cfg['storage']['chromadb'].get('anonymized_telemetry', False), allow_reset=True),
)
collection = client.get_collection('project_memories')
res = collection.get(ids=[marker])
print(res)
assert res['ids'] == [marker]
assert res['documents'][0] == 'live push marker ' + marker
assert res['metadatas'][0]['test_marker'] == marker
PY"
```

Acceptance: peer command prints the marker result and exits 0.

## Phase 6 — Pull Event and Ack Loop: Peer Queue → Local ChromaDB → Peer Acked

Seed one event on the peer queue:

```bash
ssh "$PEER" "cd '$PEER_REPO' && HAIVEMIND_CONFIG='$PEER_TMP/config.json' PYTHONPATH='$PEER_REPO' python3 - <<'PY'
import json, os
from pathlib import Path
from src.sync_service import MemorySyncService
cfg = json.loads(Path(os.environ['HAIVEMIND_CONFIG']).read_text())
svc = MemorySyncService(cfg)
marker = os.environ['RUN_ID'] + '-pull'
evt = svc.offline_queue.record_event(
    memory_id=marker,
    operation='upsert',
    category='project',
    content='live pull marker ' + marker,
    metadata={'updated_at': '2026-05-10T11:00:00+00:00', 'test_marker': marker},
    sync_enabled=True,
    confidentiality_level='normal',
    vector_clock={svc.machine_id: 1},
)
print('peer_machine_id=' + svc.machine_id)
print('pull_event_id=' + evt.event_id)
Path('$PEER_TMP/pull_event_id.txt').write_text(evt.event_id)
PY"
```

Run local sync again. This should receive the peer event and send the second lightweight ack POST.

```bash
cd "$REPO"
HAIVEMIND_CONFIG="$LOCAL_TMP/config.json" HAIVEMIND_SYNC_TOKEN="$TOKEN" PYTHONPATH="$REPO" python3 - <<'PY'
import asyncio, json, os
from pathlib import Path
from src.sync_service import MemorySyncService
cfg = json.loads(Path(os.environ['HAIVEMIND_CONFIG']).read_text())
svc = MemorySyncService(cfg)
print('local_machine_id=' + svc.machine_id)
ok = asyncio.run(svc.sync_events_with_machine(os.environ['PEER'], port=8899))
print('sync_ok=' + str(ok))
assert ok is True
PY
```

Verify local ChromaDB now has the peer marker:

```bash
cd "$REPO"
HAIVEMIND_CONFIG="$LOCAL_TMP/config.json" PYTHONPATH="$REPO" python3 - <<'PY'
import json, os
from pathlib import Path
import chromadb
from chromadb.config import Settings
cfg = json.loads(Path(os.environ['HAIVEMIND_CONFIG']).read_text())
marker = os.environ['RUN_ID'] + '-pull'
client = chromadb.PersistentClient(
    path=cfg['storage']['chromadb']['path'],
    settings=Settings(anonymized_telemetry=cfg['storage']['chromadb'].get('anonymized_telemetry', False), allow_reset=True),
)
collection = client.get_collection('project_memories')
res = collection.get(ids=[marker])
print(res)
assert res['ids'] == [marker]
assert res['documents'][0] == 'live pull marker ' + marker
PY
```

Verify peer queue marked the pull event as `acked` for the local machine.

First capture local machine id:

```bash
cd "$REPO"
LOCAL_MACHINE_ID=$(HAIVEMIND_CONFIG="$LOCAL_TMP/config.json" PYTHONPATH="$REPO" python3 - <<'PY'
import json, os
from pathlib import Path
from src.sync_service import MemorySyncService
cfg=json.loads(Path(os.environ['HAIVEMIND_CONFIG']).read_text())
print(MemorySyncService(cfg).machine_id)
PY
)
export LOCAL_MACHINE_ID
printf 'LOCAL_MACHINE_ID=%s\n' "$LOCAL_MACHINE_ID"
```

Then query peer SQLite state:

```bash
ssh "$PEER" "LOCAL_MACHINE_ID='$LOCAL_MACHINE_ID' python3 - <<'PY'
import os, sqlite3
from pathlib import Path
queue = Path('$PEER_TMP/offline_sync_queue.db')
event_id = Path('$PEER_TMP/pull_event_id.txt').read_text().strip()
con = sqlite3.connect(queue)
row = con.execute(
    'SELECT status, acked_at FROM peer_event_state WHERE peer_id=? AND event_id=?',
    (os.environ['LOCAL_MACHINE_ID'], event_id),
).fetchone()
print({'event_id': event_id, 'row': row})
assert row is not None
assert row[0] == 'acked'
PY"
```

Acceptance: row exists and status is `acked`.

## Phase 7 — Confidential Remote Event Rejection Smoke

Send a confidential event directly to the peer endpoint and verify it is rejected and not applied.

```bash
python3 - <<'PY'
import json, os, urllib.request
marker = os.environ['RUN_ID'] + '-secret'
peer = os.environ['PEER']
auth_value = os.environ['TOKEN']
payload = {
    'machine_id': 'manual-confidential-test',
    'events': [{
        'event_id': 'manual:1:upsert:' + marker,
        'memory_id': marker,
        'operation': 'upsert',
        'category': 'project',
        'content': 'should not sync ' + marker,
        'metadata': {'updated_at': '2026-05-10T12:00:00+00:00', 'test_marker': marker},
        'origin_machine': 'manual',
        'origin_sequence': 1,
        'vector_clock': {},
        'created_at': '2026-05-10T12:00:00+00:00',
        'updated_at': '2026-05-10T12:00:00+00:00',
        'sync_enabled': True,
        'confidentiality_level': 'confidential',
    }],
    'vector_clock': {},
}
req = urllib.request.Request(
    f'http://{peer}:8899/api/sync/events',
    data=json.dumps(payload).encode(),
    headers={'Content-Type': 'application/json', 'Authorization': f'Bearer {auth_value}'},
    method='POST',
)
with urllib.request.urlopen(req, timeout=20) as resp:
    body = resp.read().decode()
print(body)
assert marker in body
assert 'rejected_event_ids' in body
PY
```

Verify peer ChromaDB does not contain the secret marker:

```bash
ssh "$PEER" "cd '$PEER_REPO' && HAIVEMIND_CONFIG='$PEER_TMP/config.json' PYTHONPATH='$PEER_REPO' python3 - <<'PY'
import json, os
from pathlib import Path
import chromadb
from chromadb.config import Settings
cfg = json.loads(Path(os.environ['HAIVEMIND_CONFIG']).read_text())
marker = os.environ['RUN_ID'] + '-secret'
client = chromadb.PersistentClient(
    path=cfg['storage']['chromadb']['path'],
    settings=Settings(anonymized_telemetry=cfg['storage']['chromadb'].get('anonymized_telemetry', False), allow_reset=True),
)
try:
    collection = client.get_collection('project_memories')
    res = collection.get(ids=[marker])
    print(res)
    assert res['ids'] == []
except Exception as exc:
    print('no secret marker collection/result:', exc)
PY"
```

Acceptance: endpoint rejects the event and peer ChromaDB has no secret marker.

## Phase 8 — Cleanup

Stop only the temp peer service you started. Do not kill production Python/Claude processes.

```bash
ssh "$PEER" "if [ -f '$PEER_TMP/sync_service.pid' ]; then kill \$(cat '$PEER_TMP/sync_service.pid') 2>/dev/null || true; fi"
ssh "$PEER" "tail -100 '$PEER_TMP/sync_service.log'"
```

Do not delete temp directories until the issue transcript is posted. They are evidence.

Optionally clean later:

```bash
rm -rf "$LOCAL_TMP"
ssh "$PEER" "rm -rf '$PEER_TMP'"
```

## Phase 9 — Issue Ledger Update

Append the exact transcript to issue #20. Use `--body-file`, never `--body @file`.

```bash
cat >/tmp/issue20-live-sync.md <<EOF
## Live two-machine P2P sync verification

Peer: $PEER
Run ID: $RUN_ID

### Local readiness
<paste compile/import/pytest output>

### Peer readiness
<paste tailscale/ssh/curl status output>

### Push event local -> peer
<paste event ID and peer ChromaDB verification>

### Pull event peer -> local + ack loop
<paste peer event ID, local ChromaDB verification, peer SQLite ack row>

### Confidential remote rejection
<paste rejected_event_ids response and no-secret verification>

### Remaining risk
- None for local/unit and live two-machine smoke path.
- Broader fleet rollout still requires repeating against each target peer.
EOF

gh issue comment 20 --body-file /tmp/issue20-live-sync.md
```

Do not close #14-#20 unless the main session explicitly asks you to close them. If asked to close after this verification, close in order #14 → #20 with a short closing note referencing the live verification comment.

## Phase 10 — hAIveMind Awareness

After successful live verification, store a concise operational memory so future agents know the verified state.

Preferred if hAIveMind MCP is available:

```text
store_memory category="infrastructure" tags=["p2p-sync", "offline-first", "verified"] content="P2P offline-first sync live verification passed for <local> <-> <peer> on <date>. Verified local queue push to peer ChromaDB, peer queue pull to local ChromaDB, returned event ack loop, and confidential remote rejection. Issue #20 has transcript. Remaining rollout: repeat per peer."
```

If the hAIveMind MCP fails, stop and report the MCP failure. Do not claim hAIveMind awareness was completed.

## Final Report Format

Return this exact structure:

```text
## P2P Live Completion Result

Status: PASS | BLOCKED | FAIL
Peer: <peer>
Run ID: <run_id>

Verification:
- Local compile/import/tests: <result>
- Peer service status: <result>
- Push local -> peer: <event_id/result>
- Pull peer -> local: <event_id/result>
- Ack loop: <acked row/result>
- Confidential rejection: <result>
- Issue #20 comment: <url or not posted>
- hAIveMind awareness: <stored or blocked>

Files changed:
- <list>

Remaining risk:
- <none or exact blockers>
```

## Blocker Handling

If blocked, preserve evidence and stop with exact outputs:

- Peer unreachable: include `ping`, `ssh`, and `tailscale status` output.
- Port occupied: include `ss -ltnp | grep :8899` output and ask whether to use alternate port.
- Service startup failure: include last 100 lines of `$PEER_TMP/sync_service.log`.
- Sync failure: include local script output, peer service log tail, and queue DB status.
- hAIveMind MCP failure: include exact MCP error and stop.
