"""Room page proof: member key renders own room, cross-room/expired/revoked refused, plain words."""
import json, os, re, tempfile, time, unittest

os.environ["HAIVEMIND_ROOMS_DIR"] = tempfile.mkdtemp(prefix="hvm-room-page-test-")
os.environ["HAIVEMIND_ROOMS_HOSTS"] = "testserver,testserver:*,127.0.0.1:*"

from starlette.testclient import TestClient  # noqa: E402
from haivemind import server  # noqa: E402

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
    return token, check.group(1) + check.group(2)


def join_and_approve(c, room, member, role="member"):
    token, check = join(c, room, member, role)
    R.approve(room, member, check)
    return token


class RoomPage(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global R
        cls.c = TestClient(server.app()).__enter__()
        R = server.rooms
        cls.alice_trial = R.create_room("trial", "alice").read_text().strip()
        R.create_room("other", "alice")
        cls.alice_other = (R.dir / "owner-tokens" / "other.token").read_text().strip()
        cls.bob = join_and_approve(cls.c, "trial", "bob")
        cls.carol = join_and_approve(cls.c, "trial", "carol", "reader")

    def test_member_reads_own_room(self):
        call(self.c, self.bob, "add_entry", type="note", content="page first entry canary")
        call(self.c, self.bob, "store_memory", content="bob page memory canary", category="global")
        call(self.c, self.bob, "add_entry", type="decision", content="page second entry canary", proven="proven")
        r = self.c.get(f"/room/trial/{self.bob}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("page first entry canary", r.text)
        self.assertIn("bob page memory canary", r.text)
        self.assertLess(r.text.index("page second entry canary"), r.text.index("page first entry canary"))

    def test_cross_room_key_refused(self):
        res = call(self.c, self.alice_other, "add_entry", type="note", content="other room secret canary")
        self.assertEqual(res.get("status"), "stored")
        r = self.c.get(f"/room/other/{self.bob}")
        self.assertEqual(r.status_code, 403)
        self.assertIn("does not belong to this room", r.text)
        r2 = self.c.get(f"/room/trial/{self.bob}")
        self.assertEqual(r2.status_code, 200)
        self.assertNotIn("other room secret canary", r2.text)

    def test_expired_member_refused(self):
        token = join_and_approve(self.c, "trial", "frank")
        R.db.execute("update members set expires=? where room='trial' and name='frank'", (time.time() - 10,))
        r = self.c.get(f"/room/trial/{token}")
        self.assertEqual(r.status_code, 403)
        self.assertIn("has expired", r.text)

    def test_revoked_member_refused(self):
        token = join_and_approve(self.c, "trial", "erin")
        R.revoke("trial", "erin")
        r = self.c.get(f"/room/trial/{token}")
        self.assertEqual(r.status_code, 403)
        self.assertIn("has been revoked", r.text)
        self.assertEqual(call(self.c, token, "inbox"), 401)

    def test_pending_member_waits(self):
        call(self.c, self.bob, "add_entry", type="note", content="pending secret canary")
        token, _check = join(self.c, "trial", "grace")
        r = self.c.get(f"/room/trial/{token}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Waiting for approval", r.text)
        self.assertNotIn("pending secret canary", r.text)

    def test_plain_words_and_escaping(self):
        call(self.c, self.bob, "add_entry", type="note", content="<script>alert(1)</script> plain canary", proven="proven")
        call(self.c, self.bob, "add_entry", type="note", content="reported plain canary", proven="lead")
        r = self.c.get(f"/room/trial/{self.bob}")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Confirmed", r.text)
        self.assertIn("Reported", r.text)
        for word in ("proven", "lead", "held", "token"):
            self.assertNotIn(word, r.text.lower())
        self.assertIn("&lt;script&gt;", r.text)
        self.assertNotIn("<script>alert(1)</script>", r.text)

    def test_sections_addressed_waiting_who(self):
        call(self.c, self.bob, "add_entry", type="note", to="bob", content="addressed to bob canary")
        res = call(self.c, self.alice_trial, "handoff", to="bob", title="handoff for bob canary",
                   current_state="x", next_work=["y"])
        self.assertEqual(res.get("status"), "open")
        res = call(self.c, self.bob, "handoff", to="alice", title="bob handoff to alice canary",
                   current_state="x", next_work=["y"])
        self.assertEqual(res.get("status"), "open")
        join_and_approve(self.c, "trial", "henry")
        R.db.execute("update members set expires=? where room='trial' and name='henry'", (time.time() - 10,))
        r = self.c.get(f"/room/trial/{self.bob}")
        self.assertEqual(r.status_code, 200)
        sections = {}
        for chunk in r.text.split("<h2>")[1:]:
            heading, _, rest = chunk.partition("</h2>")
            sections[heading] = rest
        self.assertIn("addressed to bob canary", sections["Addressed to you"])
        self.assertIn("handoff for bob canary", sections["Waiting on you"])
        self.assertNotIn("bob handoff to alice canary", sections["Waiting on you"])
        self.assertIn("bob (Member)", sections["Who is in the room"])
        self.assertNotIn("henry", sections["Who is in the room"])


if __name__ == "__main__":
    unittest.main()
