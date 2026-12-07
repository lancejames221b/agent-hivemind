"""One runnable check for haivemind migrate: python -m unittest -v test_migrate (from v3/, needs the [vectors] extra)."""
import json, tempfile, unittest
from pathlib import Path

from haivemind import fleet, migrate
from haivemind.rooms import h

try:
    import chromadb
    from chromadb.config import Settings
except ImportError:
    chromadb = None


@unittest.skipUnless(chromadb, "needs the [vectors] extra")
class Migrate(unittest.TestCase):
    def test_migrate(self):
        tmp = Path(tempfile.mkdtemp(prefix="hvm-migrate-test-"))
        src = chromadb.PersistentClient(str(tmp / "chroma"), Settings(anonymized_telemetry=False))
        vec = [[0.1] * 384, [0.2] * 384, [0.3] * 384, [0.4] * 384]
        src.create_collection("global_memories").add(
            ids=["a", "b", "c"], embeddings=vec[:3], documents=["alpha deploy note", "beta rollout plan", "gamma secret gone"],
            metadatas=[{"tags": "x,y", "created_at": "2026-04-01T10:00:00", "machine_id": "generic"},
                       {"tags": "", "created_at": "2026-05-01T10:00:00", "machine_id": "max"},
                       {"tags": "", "created_at": "2026-05-02T10:00:00", "deleted_at": "2026-05-03T10:00:00",
                        "deletion_reason": "oops"}])
        src.create_collection("security_memories").add(
            ids=["d"], embeddings=vec[3:], documents=["Memory Deletion Audit Log: {}"],
            metadatas=[{"tags": "audit,deletion", "created_at": "2026-05-03T10:00:00", "audit_type": "memory_deletion"}])
        src.create_collection("empty_memories")
        cfg = tmp / "config.json"
        cfg.write_text(json.dumps({"security": {"api_tokens": {"enabled": True, "admin_token": "adm", "read_only_token": "",
                                                               "team_tokens": {"generic": "gen", "mike": "mk"}}}}))

        s = fleet.Store(tmp / "home")
        counts, _ = migrate.migrate(s, tmp / "chroma", log=lambda *a: None)
        self.assertEqual((counts["global"]["live"], counts["global"]["soft_deleted"], counts["security"]["deletion_audit"]), (2, 1, 1))
        self.assertEqual(counts["global"]["vectors"], "copied")
        self.assertEqual(migrate.import_tokens(s, cfg, skip=["mike"]), ["legacy-admin", "legacy-generic"])
        self.assertEqual(s.resolve("gen"), {"machine": "legacy-generic"})
        self.assertIsNone(s.resolve("mk"))
        self.assertEqual(s.db.execute("select token_hash from tokens where machine='legacy-admin'").fetchone()[0], h("adm"))

        a = s.get("a")
        self.assertEqual((a["category"], a["tags"], a["machine"], a["metadata"]["created_at"]), ("global", ["x", "y"], "generic", "2026-04-01T10:00:00"))
        self.assertIsNone(s.get("c"))  # soft-deleted: in the record, not retrievable, not searchable
        self.assertIsNone(s.get("d"))
        self.assertEqual(s.db.execute("select delete_reason from memories where id='c'").fetchone()[0], "oops")
        self.assertEqual([m["id"] for m in s.search("gamma alpha", semantic=False)["memories"]], ["a"])
        self.assertEqual([m["id"] for m in s.recent(limit=10)["memories"]], ["b", "a"])
        self.assertAlmostEqual(s.vec.get(ids=["b"], include=["embeddings"])["embeddings"][0][0], 0.2, places=5)
        self.assertEqual(migrate.verify(s, tmp / "chroma", log=lambda *a: None), [])
        with self.assertRaises(ValueError):
            migrate.migrate(s, tmp / "chroma")

    def test_page_with_a_vector_missing_from_hnsw(self):
        class Col:  # Chroma fails a whole page when one record's vector is missing; _page falls back per id
            def get(self, ids=None, limit=None, offset=None, include=()):
                if "embeddings" in include and (ids is None or ids == ["bad"]):
                    raise RuntimeError("Error getting embedding")
                return {"ids": ids or ["ok", "bad"], "documents": ["d", "d"], "metadatas": [{}, {}], "embeddings": [[0.5]]}
        self.assertEqual(migrate._page(Col(), 0, True)["embeddings"], [[0.5], None])


class Demote(unittest.TestCase):  # runs with or without the [vectors] extra
    def test_demote_prefix_into_security(self):
        s = fleet.Store(tempfile.mkdtemp(prefix="hvm-demote-test-"))
        obs, keep = s.add("[OBS-MEM] AMOS stealer notes", "global"), s.add("AMOS deploy runbook", "global")
        gone = s.add("[OBS-MEM] deleted one", "project"); s.delete(gone)
        self.assertIn(obs, [x["id"] for x in s.search("AMOS stealer")["memories"]])  # found before the demotion
        self.assertEqual(migrate.demote(s, "[OBS-MEM]"), 1)
        self.assertEqual(migrate.demote(s, "[OBS-MEM]"), 0)  # idempotent
        m = s.get(obs)
        self.assertEqual((m["category"], m["metadata"]["demoted_from"]), ("security", "global"))
        self.assertEqual(s.db.execute("select category from mem_fts where id=?", (obs,)).fetchone()[0], "security")
        if s.vec:
            self.assertEqual(s.vec.get(ids=[obs])["metadatas"][0]["category"], "security")
        self.assertEqual([x["id"] for x in s.search("AMOS stealer")["memories"]], [keep])  # default search leaves security out
        self.assertEqual([x["id"] for x in s.recent(limit=10)["memories"]], [keep])
        self.assertEqual([x["id"] for x in s.search("AMOS stealer", category="security")["memories"]], [obs])
        self.assertIsNone(s.get(gone))


if __name__ == "__main__":
    unittest.main()
