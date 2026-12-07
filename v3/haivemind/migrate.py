"""One-shot import of a HaiveMind 2.x Chroma store: haivemind migrate --from-chroma <dir> [--tokens-from <config.json>].

Run it on a cold copy of data/chroma, never the live directory. Every record lands in fleet.db with its id and its
original metadata verbatim. Only live records are indexed. 2.x soft-deletes and deletion-audit records land as deleted
rows: kept and recoverable, never searched (the index is always "memories where deleted is null").
"""
import datetime, hashlib, json, random, time
from pathlib import Path

from .fleet import HIDDEN
from .rooms import h

PAGE = 500  # small pages: 2.x hits SQLite's variable limit on big collections


def _ts(v):
    try:
        return datetime.datetime.fromisoformat(str(v).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _tags(v):
    if isinstance(v, str) and v.startswith("["):
        try:
            return [str(t) for t in json.loads(v)]
        except ValueError:
            pass
    return [t.strip() for t in str(v or "").split(",") if t.strip()]


def _same_model(col, vec):
    """Copy vectors only when source and target embed the same way; otherwise Chroma re-embeds on upsert."""
    def ef(c):
        cfg = c.configuration_json or {}
        return (cfg.get("embedding_function") or {}).get("name"), (cfg.get("hnsw") or {}).get("space", "l2")
    return ef(col) == ef(vec)


def _page(col, off, copy):
    """One page with embeddings (None per record when not copying). 2.x stores can have records whose vector is
    missing from the HNSW segment: Chroma then fails the whole page, so fall back to one id at a time."""
    if not copy:
        got = col.get(limit=PAGE, offset=off, include=["documents", "metadatas"])
        return got | {"embeddings": [None] * len(got["ids"])}
    try:
        got = col.get(limit=PAGE, offset=off, include=["documents", "metadatas", "embeddings"])
        return got | {"embeddings": list(got["embeddings"])}
    except Exception:
        got = col.get(limit=PAGE, offset=off, include=["documents", "metadatas"])
        emb = []
        for mid in got["ids"]:
            try:
                emb.append(col.get(ids=[mid], include=["embeddings"])["embeddings"][0])
            except Exception:
                emb.append(None)  # re-embedded from the document on upsert
        return got | {"embeddings": emb}


def migrate(store, chroma_dir, log=print):
    import chromadb
    from chromadb.config import Settings
    if store.db.execute("select count(*) from memories").fetchone()[0]:
        raise ValueError("target fleet.db already has memories; migrate into a fresh HAIVEMIND_HOME")
    src = chromadb.PersistentClient(str(chroma_dir), Settings(anonymized_telemetry=False))
    t0, counts, now = time.time(), {}, time.time()
    for col in sorted(src.list_collections(), key=lambda c: c.name):
        cat = col.name.removesuffix("_memories")
        copy = bool(store.vec) and _same_model(col, store.vec)
        c = counts[cat] = {"source": col.count(), "live": 0, "soft_deleted": 0, "deletion_audit": 0, "re_embedded": 0,
                           "vectors": "copied" if copy else ("re-embedded" if store.vec else "none")}
        for off in range(0, c["source"], PAGE):
            got = _page(col, off, copy)
            rows, live = [], []
            for i, mid in enumerate(got["ids"]):
                doc, meta = got["documents"][i] or "", dict(got["metadatas"][i] or {})
                created = _ts(meta.get("created_at")) or _ts(meta.get("timestamp")) or now
                if meta.get("deleted_at"):
                    kind, deleted, why = "soft_deleted", _ts(meta["deleted_at"]) or created, meta.get("deletion_reason") or "2.x soft delete"
                elif meta.get("audit_type") == "memory_deletion":
                    kind, deleted, why = "deletion_audit", created, "2.x deletion-audit record"
                else:
                    kind, deleted, why = "live", None, None
                    live.append(i)
                c[kind] += 1
                tags = _tags(meta.get("tags"))
                rows.append((mid, cat, json.dumps(tags), doc, meta.get("machine_id"), json.dumps(meta), created,
                             _ts(meta.get("updated_at")) or created, deleted, why))
            store.db.execute("begin")
            store.db.executemany("insert into memories values(?,?,?,?,?,?,?,?,?,?)", rows)
            store.db.executemany("insert into mem_fts values(?,?,?,?)",
                                 [(rows[i][0], rows[i][3], " ".join(json.loads(rows[i][2])), cat) for i in live])
            store.db.execute("commit")
            if store.vec and live:
                emb = got["embeddings"]
                for part, vecs in (([i for i in live if emb[i] is not None], True), ([i for i in live if emb[i] is None], False)):
                    if part:
                        store.vec.upsert(ids=[got["ids"][i] for i in part], documents=[rows[i][3] or " " for i in part],
                                         metadatas=[{"category": cat} for _ in part], embeddings=[emb[i] for i in part] if vecs else None)
                c["re_embedded"] += sum(emb[i] is None for i in live)
        log(f"{col.name:32} -> {cat:22} {c}")
    store.audit("migrate", None, "person", source=str(chroma_dir), records=sum(c["source"] for c in counts.values()))
    return counts, time.time() - t0


def import_tokens(store, config_json, skip=()):
    """2.x bearer tokens -> hashes under legacy-<name>, so no client config changes on cutover day. Values never logged.
    ponytail: 2.x read-only/admin scopes are not carried over: every imported token gets full fleet access."""
    t = json.loads(Path(config_json).read_text())["security"]["api_tokens"]
    pairs = [(k.removesuffix("_token"), v) for k, v in t.items() if k.endswith("_token") and isinstance(v, str)]
    pairs += [(k, v) for k, v in (t.get("team_tokens") or {}).items() if isinstance(v, str)]
    done = []
    for name, value in pairs:
        if name in skip or not value:
            continue
        machine = f"legacy-{name}"
        store.db.execute("insert into tokens(machine,token_hash,created) values(?,?,?)", (machine, h(value), time.time()))
        store.audit("token_add", None, "person", machine=machine, imported=True)
        done.append(machine)
    return done


def demote(store, prefix, to=HIDDEN):
    """Move live records whose content starts with prefix into category `to`: record, FTS and vector metadata.
    The old category is kept in the record's metadata as demoted_from. Run after verify (verify checks source categories)."""
    rows = store.db.execute("select id, category, meta from memories where deleted is null and category<>? and substr(content,1,?)=?",
                            (to, len(prefix), prefix)).fetchall()
    store.db.execute("begin")
    for r in rows:
        store.db.execute("update memories set category=?, meta=? where id=?", (to, json.dumps(json.loads(r["meta"]) | {"demoted_from": r["category"]}), r["id"]))
        store.db.execute("update mem_fts set category=? where id=?", (to, r["id"]))
    store.db.execute("commit")
    ids = [r["id"] for r in rows]
    for i in range(0, len(ids) if store.vec else 0, PAGE):
        store.vec.update(ids=ids[i:i + PAGE], metadatas=[{"category": to}] * len(ids[i:i + PAGE]))
    store.audit("demote", None, "person", prefix=prefix, to=to, records=len(ids))
    return len(ids)


def verify(store, chroma_dir, sample=500, log=print):
    """Counts per category, content hashes on a random sample, every live id retrievable. Returns a list of failures."""
    import chromadb
    from chromadb.config import Settings
    src, bad = chromadb.PersistentClient(str(chroma_dir), Settings(anonymized_telemetry=False)), []
    got = dict(store.db.execute("select category, count(*) from memories group by 1"))
    cols = {c.name.removesuffix("_memories"): c for c in src.list_collections()}
    for cat, col in cols.items():
        if col.count() != got.get(cat, 0):
            bad.append(f"count {cat}: source {col.count()} fleet {got.get(cat, 0)}")
    sha = lambda x: hashlib.sha256((x or "").encode()).hexdigest()
    ids = [r[0] for r in store.db.execute("select id from memories")]
    for mid in random.sample(ids, min(sample, len(ids))):
        cat, content = store.db.execute("select category, content from memories where id=?", (mid,)).fetchone()
        doc = cols[cat].get(ids=[mid], include=["documents"])["documents"]
        if not doc or sha(doc[0]) != sha(content):
            bad.append(f"content hash {mid}")
    live = [r[0] for r in store.db.execute("select id from memories where deleted is null")]
    missing = [mid for mid in live if not store.get(mid)]
    fts = store.db.execute("select count(*) from mem_fts").fetchone()[0]
    if missing:
        bad.append(f"{len(missing)} live ids not retrievable")
    if fts != len(live):
        bad.append(f"fts rows {fts} != live {len(live)}")
    if store.vec and store.vec.count() != len(live):
        bad.append(f"vector rows {store.vec.count()} != live {len(live)}")
    log(f"verify: {len(got)} categories, {min(sample, len(ids))} hashes, {len(live)} live ids retrievable, "
        f"fts {fts}, vectors {store.vec.count() if store.vec else '-'}: {'OK' if not bad else bad[:5]}")
    return bad
