# P2P Sync Solidification Fixup Plan for Local Model

Use this as the next local-model prompt. It assumes the current branch already contains the first-pass P2P sync work, but it is **not yet compliant** with `plans/p2p-sync-solidification-local-model.md`.

Repository: `/home/yari/Dev/haivemind`

Hard rules:

- Do **not** redesign the feature.
- Do **not** add dependencies.
- Do **not** commit.
- Do **not** use `git reset`, `git checkout`, or destructive git commands.
- Keep changes surgical.
- Fix only the files listed below unless a verification command proves another file is required.

Files to change:

- `src/sync_service.py`
- `tests/conftest.py` — new file
- `tests/test_event_sync_service.py`
- `src/http_mcp_server.py` — only to undo unrelated accidental edits shown below

Do not change:

- `.mcp.json`
- `config/config.json`
- docs unless verification exposes an actual doc mismatch

---

## 1. Fix exact pytest command failure

Problem:

The plan-required command fails:

```bash
pytest tests/test_offline_sync_queue.py tests/test_event_sync_service.py -q
```

Current failure:

```text
ModuleNotFoundError: No module named 'src'
```

Add a new file `tests/conftest.py` with exactly this content:

```python
"""Shared pytest setup for local source imports.

The standalone `pytest` entrypoint used by the solidification plan may not add
this repository root to sys.path in this environment. Keep tests independent of
PYTHONPATH by inserting the project root explicitly.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ROOT_STR = str(ROOT)
if ROOT_STR not in sys.path:
    sys.path.insert(0, ROOT_STR)
```

Acceptance:

```bash
pytest tests/test_offline_sync_queue.py tests/test_event_sync_service.py -q
```

must collect and run tests instead of failing during import.

---

## 2. Fix bearer-token auth so bad tokens are rejected

Problem:

`src/sync_service.py` currently has a generator-style `verify_token`:

```python
def verify_token(credentials: HTTPAuthorizationCredentials = Security(security)):
    ...
    yield secrets.compare_digest(credentials.credentials, expected)
```

This is wrong for FastAPI auth. A bad token reaches the endpoint and can return unrelated endpoint errors.

Replace the whole block from:

```python
# Global config reference for token lookup
_sync_config_ref: Dict[str, Any] = {}
```

through the end of `_set_verify_config` with exactly:

```python
# Global config reference for token lookup
_sync_config_ref: Dict[str, Any] = {}


def _expected_token() -> str:
    """Get expected sync token from env, then config, then dev fallback."""
    env_token = os.environ.get("HAIVEMIND_SYNC_TOKEN")
    if env_token:
        return env_token
    return _sync_config_ref.get("sync", {}).get("token", "your-api-token")


def verify_token(credentials: HTTPAuthorizationCredentials = Security(security)) -> bool:
    """Verify bearer token using constant-time comparison.

    Raises 401 for invalid credentials so protected endpoints cannot execute
    with a false-y dependency value.
    """
    if not secrets.compare_digest(credentials.credentials, _expected_token()):
        raise HTTPException(status_code=401, detail="Invalid or expired sync token")
    return True


def _set_verify_config(cfg: Dict[str, Any]) -> None:
    """Set the config reference for verify_token."""
    global _sync_config_ref
    _sync_config_ref = cfg
```

Also remove the obsolete `_verify_token_config_ref` variable entirely if it remains.

Add this test to `tests/test_event_sync_service.py` after the imports and helper functions, before the existing test classes:

```python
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
```

Acceptance:

```bash
python3 - <<'PY'
from fastapi.testclient import TestClient
import src.sync_service as sync_mod
sync_mod._set_verify_config({'sync': {'token': 'expected-token'}})
client = TestClient(sync_mod.app)
r = client.post('/api/trigger-sync', headers={'Authorization': 'Bearer wrong-token'})
print(r.status_code, r.text)
assert r.status_code == 401
PY
```

---

## 3. Fix ChromaDB upsert so duplicate-ID fallback cannot happen

Problem:

`_upsert_memory_in_chroma` now uses `collection.update()` for existing docs, but if update fails it falls back to `collection.add()` with the same ID. That can reintroduce duplicate-ID failures and violates issue #16’s intent.

In `src/sync_service.py`, inside `_upsert_memory_in_chroma`, replace the inner block beginning with:

```python
            try:
                existing = collection.get(ids=[event.memory_id])
```

and ending with:

```python
                    pass  # Memory already exists; silent no-op
```

with exactly:

```python
            try:
                existing = collection.get(ids=[event.memory_id])
            except Exception as get_err:
                logger.warning(
                    "Failed to check existing memory %s before upsert; treating as missing: %s",
                    event.memory_id,
                    get_err,
                )
                existing = {"documents": [], "metadatas": []}

            if existing.get("documents"):
                # Memory exists — compare (updated_at, event_id) lexicographically.
                existing_meta = existing["metadatas"][0] if existing.get("metadatas") else {}
                remote_updated = clean_meta.get("updated_at", event.updated_at)
                existing_updated = existing_meta.get("updated_at", "")

                if remote_updated == existing_updated:
                    remote_eid = clean_meta.get("sync_event_id", event.event_id)
                    existing_eid = existing_meta.get("sync_event_id", "")
                    if remote_eid <= existing_eid:
                        logger.debug(
                            "Remote event %s is older or equal by event_id; skipping ChromaDB update",
                            event.event_id,
                        )
                        return
                elif remote_updated <= existing_updated:
                    logger.debug(
                        "Remote event %s is older by updated_at; skipping ChromaDB update",
                        event.event_id,
                    )
                    return

                # Remote wins — update existing document. Do not fall back to add()
                # for an existing ID; that would reintroduce duplicate-ID errors.
                collection.update(
                    ids=[event.memory_id],
                    documents=[event.content or ""],
                    metadatas=[clean_meta],
                )
                return

            # No existing memory — add it once.
            collection.add(
                documents=[event.content or ""],
                metadatas=[clean_meta],
                ids=[event.memory_id],
            )
```

Add these tests to `tests/test_event_sync_service.py` after `TestSyncServiceAuth`:

```python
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
```

Acceptance:

```bash
pytest tests/test_event_sync_service.py -q -k 'ChromaEventMergeSemantics'
```

---

## 4. Add legacy `/api/sync` compatibility test

Add this test to `tests/test_event_sync_service.py` after the Chroma tests:

```python
class TestLegacySyncCompatibility:
    """Verify legacy /api/sync compatibility method remains available."""

    @pytest.mark.asyncio
    async def test_get_local_memories_for_sync_returns_empty_list(self, tmp_path: Path) -> None:
        from src.sync_service import MemorySyncService

        config = _make_minimal_config(tmp_path)
        config["sync"]["discovery"] = {"tailscale_enabled": False}
        service = MemorySyncService(config)

        assert await service._get_local_memories_for_sync() == []
```

---

## 5. Add remote confidential/PII rejection test at sync-service layer

Current tests cover the queue, but the plan also requires received confidential/PII events to be rejected and not applied.

Add this test to `tests/test_event_sync_service.py`:

```python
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
```

---

## 6. Undo unrelated accidental `src/http_mcp_server.py` edits

This file is outside the P2P sync plan. Restore the touched blocks manually, without git checkout/reset.

In `src/http_mcp_server.py`, replace this whole current block:

```python
    # ---- Authentication dependency (optional) ----
    def _get_jwt(self, authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
        token = None
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization.split(" ", 1)[1].strip()
        if not token:
            return {}

        # Prefer shared AuthManager if available
        if self.auth_manager is not None:
            valid, payload = self.auth_manager.validate_jwt_token(token)
            if not valid:
                return {}
            return payload

        # Local validation fallback using PyJWT if secret available
        if not self.jwt_secret:
            return {}
        try:
            import jwt  # PyJWT
            return jwt.decode(token, self.jwt_secret, algorithms=["HS256"])
        except Exception:
            return {}
```

with exactly:

```python
    # ---- Authentication dependency ----
    def _require_jwt(self, authorization: Optional[str] = Header(None)) -> Dict[str, Any]:
        token = None
        if authorization and authorization.lower().startswith("bearer "):
            token = authorization.split(" ", 1)[1].strip()
        if not token:
            raise HTTPException(status_code=401, detail="Missing Bearer token")

        # Prefer shared AuthManager if available
        if self.auth_manager is not None:
            valid, payload = self.auth_manager.validate_jwt_token(token)
            if not valid:
                raise HTTPException(status_code=401, detail="Invalid or expired token")
            return payload

        # Local validation fallback using PyJWT if secret available
        if not self.jwt_secret:
            raise HTTPException(status_code=500, detail="JWT not configured")
        try:
            import jwt  # PyJWT
            payload = jwt.decode(token, self.jwt_secret, algorithms=["HS256"])
            return payload
        except Exception:
            raise HTTPException(status_code=401, detail="Invalid or expired token")
```

Then replace:

```python
async def handle_mcp_request(request: MCPRequest, _payload: Dict[str, Any] = Depends(self._get_jwt)) -> MCPResponse:
```

with:

```python
async def handle_mcp_request(request: MCPRequest, _: Dict[str, Any] = Depends(self._require_jwt)) -> MCPResponse:
```

Replace:

```python
async def get_capabilities(_payload: Dict[str, Any] = Depends(self._get_jwt)):
```

with:

```python
async def get_capabilities(_: Dict[str, Any] = Depends(self._require_jwt)):
```

Replace the subprocess line:

```python
        process = await asyncio.create_subprocess_exec(
            "/home/generic/dev/haivemind/haivemind-mcp-server/venv/bin/python", "/home/generic/dev/haivemind/haivemind-mcp-server/src/memory_server.py",
```

with:

```python
        process = await asyncio.create_subprocess_exec(
            "python3", "/home/generic/haivemind-mcp-server/src/memory_server.py",
```

Acceptance:

```bash
git diff -- src/http_mcp_server.py
```

should produce no output.

---

## 7. Correct GitHub issue comments

The latest issue comments currently contain literal `@file /tmp/issueXX.md`. Do not use that syntax again.

Use `--body-file`, not `--body @file`.

After all fixes and verification pass, post correction comments:

````bash
cat >/tmp/issue20-final.md <<'EOF'
## Final corrected verification

The previous `@file /tmp/issue20.md` comment was posted incorrectly. This comment contains the actual final verification.

```bash
python3 -m py_compile src/offline_sync_queue.py src/sync_service.py src/memory_server.py
````

Result: py_compile ok

```bash
PYTHONPATH=/home/yari/Dev/haivemind python3 -c "from src.sync_service import MemorySyncService; print('package import ok')"
```

Result: package import ok

```bash
PYTHONPATH=/home/yari/Dev/haivemind/src python3 -c "from sync_service import MemorySyncService; print('script import ok')"
```

Result: script import ok

```bash
pytest tests/test_offline_sync_queue.py tests/test_event_sync_service.py -q
```

Result: <paste exact result>

## Remaining risk

- Live two-machine sync still requires peer connectivity.
  EOF

gh issue comment 20 --body-file /tmp/issue20-final.md

````

Also add short correction comments to #14-#19:

```bash
for n in 14 15 16 17 18 19; do
  cat >/tmp/issue${n}-correction.md <<EOF
## Correction

The previous \`@file /tmp/issue${n}.md\` comment was posted incorrectly. See issue #20 for the corrected final verification transcript.
EOF
  gh issue comment "$n" --body-file "/tmp/issue${n}-correction.md"
done
````

---

## 8. Required final verification commands

Run these exact commands from `/home/yari/Dev/haivemind`:

```bash
python3 -m py_compile src/offline_sync_queue.py src/sync_service.py src/memory_server.py
PYTHONPATH=/home/yari/Dev/haivemind python3 -c "from src.sync_service import MemorySyncService; print('package import ok')"
PYTHONPATH=/home/yari/Dev/haivemind/src python3 -c "from sync_service import MemorySyncService; print('script import ok')"
pytest tests/test_offline_sync_queue.py tests/test_event_sync_service.py -q
python3 - <<'PY'
from fastapi.testclient import TestClient
import src.sync_service as sync_mod
sync_mod._set_verify_config({'sync': {'token': 'expected-token'}})
client = TestClient(sync_mod.app)
r = client.post('/api/trigger-sync', headers={'Authorization': 'Bearer wrong-token'})
print(r.status_code, r.text)
assert r.status_code == 401
PY
git diff --check
git diff -- src/http_mcp_server.py
```

Expected:

- py_compile exits 0
- package import prints `package import ok`
- script import prints `script import ok`
- exact `pytest ... -q` command passes
- bad-token test prints status `401`
- `git diff --check` has no output
- `git diff -- src/http_mcp_server.py` has no output

Stop after posting issue comments and report:

- files changed
- exact command output
- remaining risk: live two-machine sync not verified until peer connectivity exists
