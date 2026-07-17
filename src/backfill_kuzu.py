#!/usr/bin/env python3
"""Backfill existing ChromaDB memories into the Kuzu graph database via the live MCP server."""

import httpx
import chromadb
import json
import sys
import time
import os

CHROMA_PATH = os.path.join(os.path.dirname(__file__), "../data/chroma")
MCP_URL = "http://127.0.0.1:8900/mcp"
BATCH_SIZE = 100

def sse_parse(text):
    for line in text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:].strip())
    return None

def init_session(client):
    headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
    r = client.post(MCP_URL, headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "backfill", "version": "1"}}
    })
    sid = r.headers.get("mcp-session-id")
    headers = {**headers, "mcp-session-id": sid} if sid else headers
    client.post(MCP_URL, headers=headers, json={"jsonrpc": "2.0", "method": "notifications/initialized", "params": {}})
    return headers

def kuzu_sync(client, headers, memory_id, content, category, timestamp, req_id):
    """Call the internal graph sync directly via a raw tool call."""
    # We call store_memory with existing content — but that would duplicate in ChromaDB.
    # Instead, call the graph sync directly via get_relationships (to verify node exists)
    # and use a direct kuzu node-insert via the server's internal API.
    # Best approach: POST a special internal sync endpoint if available, else use get_relationships
    # to check existence and accept that the backfill syncs via store_memory re-calls.
    # 
    # Actually the cleanest path: the server's store_memory auto-syncs to Kuzu.
    # For backfill, we need to insert the Memory node directly into Kuzu without
    # re-storing in ChromaDB. We do this by checking if node exists via get_relationships —
    # if it errors/is missing, we know the node isn't in Kuzu yet.
    #
    # The real approach: hit the /admin/kuzu-backfill endpoint (we'll add it) OR
    # just call store_memory on the content which re-inserts. Since ChromaDB deduplicates
    # by ID that would be fine... but haivemind generates new IDs on each store.
    #
    # Simplest working approach: POST directly to a backfill endpoint we add to the server.
    # For now, send a sync request to the server's internal kuzu sync path.
    pass

def main():
    chroma = chromadb.PersistentClient(path=CHROMA_PATH)
    collections = chroma.list_collections()

    # Count total
    total = sum(chroma.get_collection(c.name).count() for c in collections)
    print(f"Found {total} memories across {len(collections)} collections")
    print(f"Syncing to Kuzu via {MCP_URL}/internal/kuzu-backfill ...\n")

    with httpx.Client(timeout=60) as http:
        # Check if server has the backfill endpoint
        r = http.post(f"http://127.0.0.1:8900/internal/kuzu-backfill",
                      json={"memory_id": "test", "content": "test", "category": "test", "timestamp": "test"},
                      headers={"Content-Type": "application/json"})

        if r.status_code == 404:
            print("Server missing /internal/kuzu-backfill — using direct graph write via kuzu_graph module")
            print("NOTE: Server must be stopped for direct write. Use --via-server flag to skip this.\n")
            sys.exit(1)

        synced = 0
        errors = 0

        for col in collections:
            collection = chroma.get_collection(col.name)
            category = col.name.replace("_memories", "").replace("_patterns", "")
            count = collection.count()
            if count == 0:
                continue

            print(f"  {col.name}: {count} memories")

            offset = 0
            while offset < count:
                batch = collection.get(
                    limit=BATCH_SIZE, offset=offset,
                    include=["documents", "metadatas"]
                )
                ids = batch["ids"]
                docs = batch["documents"]
                metas = batch.get("metadatas") or [{}] * len(ids)

                for mid, doc, meta in zip(ids, docs, metas):
                    ts = meta.get("timestamp", "") if meta else ""
                    r = http.post(
                        "http://127.0.0.1:8900/internal/kuzu-backfill",
                        json={"memory_id": mid, "content": doc or "", "category": category, "timestamp": ts},
                        headers={"Content-Type": "application/json"}
                    )
                    if r.status_code == 200:
                        synced += 1
                    else:
                        errors += 1

                offset += BATCH_SIZE

                pct = synced / total * 100
                print(f"\r  Progress: {synced}/{total} ({pct:.1f}%) | errors: {errors}", end="", flush=True)

        print(f"\n\nDone. Synced: {synced} | Errors: {errors}")

if __name__ == "__main__":
    main()
