"""Workshare core proof: append-only entries, no cross-project leak, addressing, global taint, provenance."""
import hashlib, json, os, re, sqlite3, tempfile, threading, unittest

os.environ["HAIVEMIND_ROOMS_DIR"] = tempfile.mkdtemp(prefix="hvm-workshare-test-")
os.environ["HAIVEMIND_ROOMS_HOSTS"] = "testserver,testserver:*,127.0.0.1:*"

from starlette.testclient import TestClient  # noqa: E402
from haivemind import rooms as rooms_mod, server  # noqa: E402
from haivemind.rooms import h  # noqa: E402

HDR = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


def call(c, token, tool, **args):
    r = c.post("/mcp", headers=HDR | ({"Authorization": f"Bearer {token}"} if token else {}),
               json={"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": args}})
    if r.status_code != 200:
        return r.status_code
    res = server.rpc(r.text)["result"]
    if res.get("isError"):
        return {"error": res["content"][0]["text"]}
    if "structuredContent" in res and "result" in res["structuredContent"]:
        return res["structuredContent"]["result"]
    return json.loads(res["content"][0]["text"])


def join(c, room, member, role="member"):
    code = R.invite(room, member, role)
    assert c.get(f"/join/{code}").status_code == 200
    page = c.post(f"/join/{code}").text
    token = re.search(r"Bearer (hvm_r_[\w-]+)", page).group(1)
    check = re.search(r"class=big>(\d{3})-(\d{3})<", page)
    return code, token, check.group(1) + check.group(2)


class Workshare(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global R
        cls.c = TestClient(server.app()).__enter__()
        R = server.rooms
        cls.alice_trial = R.create_room("trial", "alice").read_text().strip()
        R.create_room("other", "alice")
        cls.alice_other = (R.dir / "owner-tokens" / "other.token").read_text().strip()
        _, cls.bob, check = join(cls.c, "trial", "bob")
        R.approve("trial", "bob", check)
        _, cls.carol, check = join(cls.c, "trial", "carol", "reader")
        R.approve("trial", "carol", check)

    def setUp(self):
        R.db.execute("delete from foreign_reads where owner='alice'")

    def _ids(self, rows):
        return [r["id"] for r in rows]

    def test_01_append_only(self):
        res = call(self.c, self.alice_trial, "add_entry", type="note", content="append-only canary one")
        self.assertEqual(res["status"], "stored")
        eid = res["entry_id"]
        with self.assertRaises(sqlite3.IntegrityError):
            R.db.execute("update entries set content='tampered' where id=?", (eid,))
        with self.assertRaises(sqlite3.IntegrityError):
            R.db.execute("delete from entries where id=?", (eid,))
        row = R.db.execute("select * from entries where id=?", (eid,)).fetchone()
        with self.assertRaises(sqlite3.IntegrityError):
            R.db.execute("insert or replace into entries values(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                         tuple(row)[:10] + ("tampered",) + tuple(row)[11:])
        self.assertEqual(R.db.execute("select content from entries where id=?", (eid,)).fetchone()[0],
                         "append-only canary one")
        r = self.c.post("/mcp", headers=HDR | {"Authorization": f"Bearer {self.alice_trial}"},
                       json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        names = {t["name"] for t in server.rpc(r.text)["result"]["tools"]}
        self.assertNotIn("update_entry", names)
        self.assertNotIn("delete_entry", names)

    def test_02_no_cross_project_leak(self):
        res = call(self.c, self.alice_trial, "add_entry", type="note",
                  content="cross-project canary zebra-xyz")
        self.assertEqual(res["status"], "stored")
        self.assertIn("error", call(self.c, self.alice_other, "get_entry", entry_id=res["entry_id"]))
        self.assertEqual(call(self.c, self.alice_other, "list_entries"), [])
        self.assertEqual(call(self.c, self.alice_other, "entries_for"), [])

    def test_03_addressing_only_named_members(self):
        res = call(self.c, self.alice_trial, "add_entry", type="note", to="bob",
                  content="addressed to bob only")
        self.assertEqual(res["status"], "stored")
        self.assertIn(res["entry_id"], self._ids(call(self.c, self.bob, "entries_for")))
        self.assertNotIn(res["entry_id"], self._ids(call(self.c, self.carol, "entries_for")))
        self.assertIn(res["entry_id"], self._ids(call(self.c, self.alice_trial, "list_entries")))
        self.assertIn("error", call(self.c, self.alice_trial, "add_entry", type="note",
                                   to="stranger", content="nowhere"))

    def test_04_hold_cross_project(self):
        bob_entry = call(self.c, self.bob, "add_entry", type="note", content="bob guest content")
        self.assertEqual(bob_entry["status"], "stored")
        got = call(self.c, self.alice_trial, "get_entry", entry_id=bob_entry["entry_id"])
        self.assertEqual(got["id"], bob_entry["entry_id"])
        held_other = call(self.c, self.alice_other, "add_entry", type="note", content="plain note other")
        self.assertEqual(held_other["status"], "waiting_for_person")
        self.assertIn("taint:read_room_content_recently", held_other["reasons"])
        held_same = call(self.c, self.alice_trial, "add_entry", type="note", content="plain note trial")
        self.assertEqual(held_same["status"], "waiting_for_person")
        self.assertIn("taint:read_room_content_recently", held_same["reasons"])

    def test_05_provenance_and_chain(self):
        held = call(self.c, self.alice_trial, "add_entry", type="decision",
                    content="first provenance entry", source="email")
        self.assertEqual(held["status"], "waiting_for_person")
        first = R.pending_decide(held["pending_id"], True)
        self.assertEqual(first["status"], "stored")
        second = call(self.c, self.alice_trial, "add_entry", type="note",
                      content="second provenance entry", proven="proven", reply_to=first["entry_id"])
        self.assertEqual(second["status"], "stored")
        got_first = call(self.c, self.alice_trial, "get_entry", entry_id=first["entry_id"])
        self.assertEqual(got_first["author"], "alice")
        self.assertEqual(got_first["source"], "email")
        self.assertEqual(got_first["proven"], "lead")
        self.assertIsNone(got_first["reply_to"])
        got_second = call(self.c, self.alice_trial, "get_entry", entry_id=second["entry_id"])
        self.assertEqual(got_second["proven"], "proven")
        self.assertEqual(got_second["reply_to"], first["entry_id"])
        row1 = R.db.execute("select * from entries where id=?", (first["entry_id"],)).fetchone()
        row2 = R.db.execute("select * from entries where id=?", (second["entry_id"],)).fetchone()
        self.assertEqual(row2["prev"], row1["hash"])
        recomputed = h(f"{row2['prev']}|{row2['id']}|{row2['room']}|{row2['author']}|{row2['type']}"
                       f"|{row2['to_member'] or ''}|{int(row2['open'])}|{row2['proven']}"
                       f"|{row2['reply_to'] or ''}|{row2['detail_location'] or ''}|{row2['source']}"
                       f"|{row2['content']}|{row2['created']}")
        self.assertEqual(recomputed, row2["hash"])
        self.assertIn("error", call(self.c, self.alice_trial, "add_entry", type="finding", content="x"))
        self.assertIn("error", call(self.c, self.alice_trial, "add_entry", type="note",
                                    content="x", proven="maybe"))

    def test_06_secret_in_each_field_refused(self):
        secret = "AKIA" + "Q" * 16
        for kwargs in ({"content": f"key {secret}"},
                       {"content": "plain", "detail_location": f"see {secret}"},
                       {"content": "plain", "source": secret}):
            res = call(self.c, self.alice_trial, "add_entry", type="note", **kwargs)
            self.assertIn("error", res)
            self.assertIn("refused", res["error"])
            self.assertNotIn(secret, res["error"])

    def test_07_entry_cap_counts_entry_events(self):
        token = R.create_room("caproom", "alice").read_text().strip()
        policy = R.dir / "policy" / "caproom.toml"
        policy.write_text(policy.read_text().replace("max_auto_per_hour = 20", "max_auto_per_hour = 1"))
        first = call(self.c, token, "add_entry", type="note", content="cap first entry")
        self.assertEqual(first["status"], "stored")
        held = call(self.c, token, "add_entry", type="note", content="cap second entry")
        self.assertEqual(held["status"], "waiting_for_person")
        self.assertIn("cap:max_auto_per_hour", held["reasons"])

    def test_08_two_writer_chain_no_fork(self):
        d = tempfile.mkdtemp(prefix="hvm-chain-test-")
        a, b = rooms_mod.Rooms(d), rooms_mod.Rooms(d)
        m = {"room": "chain", "name": "alice"}

        def writer(r):
            for i in range(100):
                r._insert_entry(m, type="note", content=f"entry {i}", to=None, open=True,
                                proven="lead", reply_to=None, detail_location=None, source="fleet")

        ts = [threading.Thread(target=writer, args=(x,)) for x in (a, b)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        rows = a.db.execute("select * from entries where room='chain' order by rowid").fetchall()
        self.assertEqual(len(rows), 200)
        prev = "0" * 64
        for r in rows:
            self.assertEqual(r["prev"], prev)
            prev = r["hash"]

    def test_09_inbox_shows_addressed_entries(self):
        first = call(self.c, self.alice_trial, "add_entry", type="note", to="bob", content="inbox entry for bob one")
        second = call(self.c, self.alice_trial, "add_entry", type="note", to="bob", content="inbox entry for bob two")
        self.assertEqual(second["status"], "stored")
        box = call(self.c, self.bob, "inbox")
        ids = [e["id"] for e in box["entries"]]
        self.assertIn(first["entry_id"], ids)
        self.assertLess(ids.index(second["entry_id"]), ids.index(first["entry_id"]))

    def test_10_update_delete_entry_id_plain(self):
        res = call(self.c, self.alice_trial, "add_entry", type="note", content="entry id plain check")
        eid = res["entry_id"]
        upd = call(self.c, self.alice_trial, "update_memory", memory_id=eid, content="tampered")
        dele = call(self.c, self.alice_trial, "delete_memory", memory_id=eid)
        for r in (upd, dele):
            self.assertIn("is an entry", r["error"])
            self.assertIn("append-only", r["error"])


if __name__ == "__main__":
    unittest.main()
