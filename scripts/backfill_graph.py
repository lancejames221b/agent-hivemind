#!/usr/bin/env python3
"""
Backfill existing ChromaDB memories into the Kuzu graph database.

Reads all memories from ChromaDB and writes them as Memory nodes in Kuzu.
Relationships are NOT inferred - only nodes are created. Run once after
enabling graph integration on an existing installation.

Usage:
    python scripts/backfill_graph.py
    python scripts/backfill_graph.py --dry-run
    python scripts/backfill_graph.py --batch-size 500
"""

import sys
import argparse
import logging
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
logger = logging.getLogger("backfill_graph")


def parse_args():
    p = argparse.ArgumentParser(description="Backfill ChromaDB memories into Kuzu graph")
    p.add_argument("--dry-run", action="store_true", help="Count memories without writing")
    p.add_argument("--batch-size", type=int, default=250, help="Memories per progress log line")
    p.add_argument("--db-path", help="Override Kuzu DB path")
    p.add_argument("--chroma-path", help="Override ChromaDB path")
    return p.parse_args()


def main():
    args = parse_args()

    # --- Kuzu ---
    try:
        from kuzu_graph import KuzuGraph
    except ImportError:
        logger.error("kuzu_graph not found - is the venv active?")
        sys.exit(1)

    graph = KuzuGraph(db_path=args.db_path)
    if not graph.kuzu_available:
        logger.error("Kuzu not available - run: pip install kuzu")
        sys.exit(1)

    logger.info(f"Kuzu DB: {graph.db_path}")

    # --- ChromaDB ---
    try:
        import chromadb
    except ImportError:
        logger.error("chromadb not installed")
        sys.exit(1)

    chroma_path = args.chroma_path or str(Path(__file__).parent.parent / "data" / "chroma")
    logger.info(f"ChromaDB path: {chroma_path}")

    client = chromadb.PersistentClient(path=chroma_path)
    collections = client.list_collections()
    logger.info(f"Found {len(collections)} collections: {[c.name for c in collections]}")

    total_written = 0
    total_skipped = 0
    total_errors = 0

    for col in collections:
        collection = client.get_collection(col.name)
        results = collection.get(include=["documents", "metadatas"])

        ids = results.get("ids", [])
        documents = results.get("documents", []) or [""] * len(ids)
        metadatas = results.get("metadatas", []) or [{}] * len(ids)

        logger.info(f"Collection '{col.name}': {len(ids)} memories")

        if args.dry_run:
            total_written += len(ids)
            continue

        for i, (mem_id, doc, meta) in enumerate(zip(ids, documents, metadatas)):
            try:
                graph.store_memory(
                    memory_id=mem_id,
                    timestamp=meta.get("timestamp", ""),
                    content=doc or "",
                    category=meta.get("category", "global"),
                    confidentiality_level=meta.get("confidentiality_level", "normal"),
                )
                total_written += 1
            except Exception as e:
                logger.warning(f"  Skip {mem_id}: {e}")
                total_errors += 1

            if (i + 1) % args.batch_size == 0:
                logger.info(f"  {col.name}: {i + 1}/{len(ids)} processed...")

    if args.dry_run:
        logger.info(f"DRY RUN: would backfill {total_written} memories")
    else:
        logger.info(f"Done. written={total_written} errors={total_errors}")


if __name__ == "__main__":
    main()
