"""One runnable check for fleet mode: python -m unittest -v test_fleet.
Both servers run for real on loopback; the fleet reaches the room over HTTP like it does in production."""
import json, os, re, socket, tempfile, threading, time, unittest, urllib.error, urllib.request

TMP = tempfile.mkdtemp(prefix="hvm-fleet-test-")

import uvicorn  # noqa: E402
from haivemind import fleet, server  # noqa: E402


def start(asgi):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    srv = uvicorn.Server(uvicorn.Config(asgi, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    while not srv.started:  # FastMCP serves one app per process: run this file on its own, not with test_rooms
        assert t.is_alive(), "server failed to start"
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}"


def call(url, token, tool, **args):
    req = urllib.request.Request(url + "/mcp", json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                           "params": {"name": tool, "arguments": args}}).encode(),
                                 {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                                  "Accept": "application/json, text/event-stream"})
    try:
        res = server.rpc(urllib.request.urlopen(req, timeout=20).read())["result"]  # SSE, like 2.x
    except urllib.error.HTTPError as e:
        return e.code
    text = res["content"][0]["text"]
    try:
        return json.loads(text)
    except ValueError:
        return text


class Fleet(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.rooms_url = start(server.app(TMP + "/rooms"))
        R = cls.R = server.rooms
        cls.owner = R.create_room("proj", "alice").read_text().strip()
        code = R.invite("proj", "bob")
        page = urllib.request.urlopen(urllib.request.Request(f"{cls.rooms_url}/join/{code}", b"", method="POST")).read().decode()
        cls.bob = re.search(r"Bearer (hvm_r_[\w-]+)", page).group(1)
        R.approve("proj", "bob", "".join(re.search(r"class=big>(\d{3})-(\d{3})<", page).groups()))
        cls.S = fleet.Store(TMP + "/fleet")
        cls.tok = cls.S.token_add("laptop")
        cls.url = start(fleet.app(cls.S, fleet.RoomLink(TMP + "/rooms", cls.rooms_url),
                                  ["127.0.0.1:*", "box.example.ts.net", "box.example.ts.net:*", "host.docker.internal:8900"]))

    def store(self, content, **kw):
        return call(self.url, self.tok, "store_memory", content=content, **kw).split("ID: ")[1]

    def test_01_update_twice_reads_back(self):  # D1
        mid = self.store("draft one")
        for text in ("draft two", "draft three"):
            self.assertIn("updated successfully", call(self.url, self.tok, "update_memory", memory_id=mid, content=text))
        got = call(self.url, self.tok, "retrieve_memory", memory_id=mid)
        self.assertEqual(got["content"], "draft three")
        self.assertGreater(got["updated_at"], got["created_at"])

    def test_02_unknown_category_round_trip(self):  # D3
        mid = self.store("ops note about deploys", category="ew-keys")
        by_filter = call(self.url, self.tok, "search_memories", query="deploys", category="ew-keys")["memories"]
        self.assertEqual([(m["id"], m["category"]) for m in by_filter], [(mid, "ew-keys")])
        self.assertIn("ew-keys", call(self.url, self.tok, "get_memory_stats")["categories"])

    def test_03_exact_token_and_natural_language(self):
        for i in range(20):
            self.store(f"unrelated filler note {i} about lunch and weather")
        mid = self.store("Channel 1472274149601706005: we decided ingest retries use exponential backoff")
        exact = call(self.url, self.tok, "search_memories", query="1472274149601706005", limit=4)
        natural = call(self.url, self.tok, "search_memories", query="what did we decide about the ingest retry backoff?", limit=4)
        self.assertEqual(exact["memories"][0]["id"], mid)
        self.assertEqual(natural["memories"][0]["id"], mid)
        self.assertEqual(set(natural["pagination"]), {"total", "limit", "offset", "has_more"})

    def test_04_room_content_absent_from_fleet_search(self):
        self.assertEqual(call(self.rooms_url, self.bob, "store_memory", content="bob wrote quokkacanary here")["status"], "stored")
        got = call(self.url, self.tok, "search_memories", query="quokkacanary")["memories"]  # hybrid never comes back empty
        self.assertFalse([m for m in got if "quokkacanary" in m["content"]])
        self.assertEqual(call(self.url, self.tok, "get_recent_memories", limit=100)["pagination"]["total"],
                         self.S.stats()["total_memories"])
        self.assertTrue(call(self.url, self.tok, "search_memories", query="quokkacanary", room="proj")["memories"])

    def test_05_share_honours_room_policy(self):
        self.R.db.execute("update members set last_foreign_read=null where room='proj' and role='owner'")
        mid = self.store("Decision: ship the retry wrapper", category="decision")
        pre = call(self.url, self.tok, "share", room="proj", memory_ids=[mid])
        self.assertEqual(pre["status"], "preview")
        swapped = call(self.url, self.tok, "share", room="proj", content="something else", confirm=pre["confirm"])
        self.assertIn("error", swapped)  # a code only sends the exact payload it was issued for
        pre = call(self.url, self.tok, "share", room="proj", memory_ids=[mid])
        sent = call(self.url, self.tok, "share", room="proj", memory_ids=[mid], confirm=pre["confirm"])
        self.assertEqual(sent["results"][0]["status"], "stored")
        self.assertTrue(call(self.rooms_url, self.bob, "search_memories", query="retry wrapper")["memories"])
        leak = self.store("aws key " + "AKIA" + "Q" * 16, category="decision")
        pre = call(self.url, self.tok, "share", room="proj", memory_ids=[leak])
        res = call(self.url, self.tok, "share", room="proj", memory_ids=[leak], confirm=pre["confirm"])["results"][0]
        self.assertIn("refused by room policy", res["error"]); self.assertNotIn("AKIA", res["error"])
        self.assertEqual(call(self.rooms_url, self.bob, "search_memories", query="aws key")["memories"], [])

    def test_06_handoff_and_inbox(self):
        self.R.db.execute("update members set last_foreign_read=null where room='proj' and role='owner'")
        ref = self.store("Retry design: cap at 5 tries", category="decision")
        args = dict(room="proj", to="bob", title="Finish retries", current_state="Wrapper in", next_work=["load test"], memory_ids=[ref])
        pre = call(self.url, self.tok, "handoff", **args)
        h = call(self.url, self.tok, "handoff", confirm=pre["confirm"], **args)
        self.assertEqual(h["status"], "open")
        box = call(self.rooms_url, self.bob, "inbox")
        self.assertEqual([x["title"] for x in box["handoffs"] if x["id"] == h["handoff_id"]], ["Finish retries"])
        self.assertEqual(call(self.url, self.tok, "update_handoff", handoff_id="proj:" + h["handoff_id"], status="done")["status"], "done")

    def test_07_tokens(self):
        self.assertEqual(call(self.url, self.owner, "get_memory_stats"), 401)  # a room token is not a fleet token
        self.assertEqual(call(self.url, "hvm_f_nope", "get_memory_stats"), 401)
        tmp = self.S.token_add("old-phone")
        self.assertIn("total_memories", call(self.url, tmp, "get_memory_stats"))
        self.S.token_revoke("old-phone")
        self.assertEqual(call(self.url, tmp, "get_memory_stats"), 401)
        self.assertNotIn(tmp, (self.S.dir / "fleet.db").read_bytes().decode("latin-1"))  # hashes only at rest

    def test_08_vault_and_soft_delete(self):
        self.assertIn("Successfully saved", call(self.url, self.tok, "push_vault_file", filename="a.md", content="hi"))
        self.assertEqual(call(self.url, self.tok, "pull_vault_file", filename="a.md"), "# a.md\n\nhi")
        self.assertIn("Invalid filename", call(self.url, self.tok, "pull_vault_file", filename="../fleet.db"))
        mid = self.store("temporary wombat")
        self.assertIn("recycle bin", call(self.url, self.tok, "delete_memory", memory_id=mid))
        self.assertNotIn(mid, [m["id"] for m in call(self.url, self.tok, "search_memories", query="temporary wombat", limit=100)["memories"]])
        self.assertEqual(self.S.db.execute("select count(*) from memories where id=?", (mid,)).fetchone()[0], 1)
        self.assertTrue(self.S.audit_verify()[0])

    def test_09_host_header_and_hidden_category(self):  # B2: Tailscale Serve and docker0 Host headers; B4: security opt-in
        def host(h):
            req = urllib.request.Request(self.url + "/mcp", b'{"jsonrpc":"2.0","id":1,"method":"tools/list"}',
                                         {"Host": h, "Authorization": f"Bearer {self.tok}", "Content-Type": "application/json",
                                          "Accept": "application/json, text/event-stream"})
            try:
                return urllib.request.urlopen(req, timeout=20).status
            except urllib.error.HTTPError as e:
                return e.code
        self.assertEqual([host(x) for x in ("box.example.ts.net", "box.example.ts.net:443",
                                            "host.docker.internal:8900", "host.docker.internal:9999", "evil.example")],
                         [200, 200, 200, 421, 421])
        sec = self.store("[OBS-MEM] ostrichioc indicator list", category="security")
        ids = lambda **kw: [m["id"] for m in call(self.url, self.tok, kw.pop("tool", "search_memories"), limit=100, **kw)["memories"]]
        self.assertNotIn(sec, ids(query="ostrichioc indicator list"))
        self.assertNotIn(sec, ids(tool="get_recent_memories"))
        self.assertEqual(ids(query="ostrichioc", category="security")[0], sec)

    def test_10_handoff_note_is_previewed(self):
        hid = call(self.rooms_url, self.bob, "handoff", to="alice", title="t10", current_state="s", next_work="n")["handoff_id"]
        args = dict(handoff_id="proj:" + hid, status="done", note="shipped")
        pre = call(self.url, self.tok, "update_handoff", **args)
        self.assertEqual(pre["status"], "preview")
        self.assertIn("confirm", pre)
        self.assertEqual(self.R.db.execute("select status from handoffs where id=?", (hid,)).fetchone()[0], "open")
        done = call(self.url, self.tok, "update_handoff", confirm=pre["confirm"], **args)
        self.assertEqual(done["status"], "done")
        self.assertIn("note", done)


class MaskedConfig(unittest.TestCase):
    def test_config_survives_an_unreadable_home(self):
        """A sandboxed unit that hides the fleet dir used to crash the rooms process at start (EACCES on config.toml)."""
        from haivemind import cli
        root = tempfile.mkdtemp(prefix="hvm-masked-test-")
        os.makedirs(root + "/hidden/sub"); os.chmod(root + "/hidden", 0)
        old = os.environ.get("HAIVEMIND_HOME"); os.environ["HAIVEMIND_HOME"] = root + "/hidden/sub"
        try:
            if os.access(root + "/hidden/sub", os.R_OK | os.X_OK):
                self.skipTest("permissions not enforced (running as root)")
            self.assertEqual(cli.config()["listen"], "127.0.0.1:8900")  # defaults, no PermissionError
        finally:
            os.chmod(root + "/hidden", 0o700)
            os.environ.pop("HAIVEMIND_HOME") if old is None else os.environ.__setitem__("HAIVEMIND_HOME", old)


if __name__ == "__main__":
    unittest.main()
