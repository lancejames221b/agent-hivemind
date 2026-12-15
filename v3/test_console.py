"""One runnable check for the owner console: python -m unittest -v test_console."""
import os, re, socket, tempfile, time, unittest

TMP = tempfile.mkdtemp(prefix="hvm-console-test-")
os.environ["HAIVEMIND_ROOMS_URL"] = "http://127.0.0.1:8910"

from starlette.testclient import TestClient  # noqa: E402
from haivemind import console, fleet, server  # noqa: E402
from haivemind.rooms import Rooms, h  # noqa: E402

BASE = "http://127.0.0.1:8900"


def client(peer="127.0.0.1"):
    return TestClient(APP, base_url=BASE, client=(peer, 50000), follow_redirects=False)


def csrf(page):
    return re.search(r'name="csrf" value="([^"]+)"', page).group(1)


class Console(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        global APP
        cls.S = fleet.Store(TMP + "/fleet", vectors=False)
        cls.R = Rooms(TMP + "/rooms")
        owner_token = cls.R.create_room("gg", "alice").read_text().strip()
        cls.check = cls.R.redeem(cls.R.invite("gg", "bob"))[1]
        cls.held = cls.R.store(cls.R.resolve(owner_token), "def deploy():\n    pass", category="code")["pending_id"]
        APP = fleet.app(cls.S, fleet.RoomLink(TMP + "/rooms", "http://127.0.0.1:9"), ["127.0.0.1:*", "localhost:*", "box.example.ts.net"],
                        console_tailscale_users=("owner@example.com",), owner="Alex")
        cls.c = client().__enter__()
        r = cls.c.get(f"/console/login/{console.login_code(cls.S)}")
        cls.cookie = r.headers["set-cookie"]
        cls.c.cookies.set(console.COOKIE, r.cookies[console.COOKIE])

    def test_login_link_single_use_and_expiry(self):
        self.assertIn("httponly", self.cookie.lower()); self.assertIn("samesite=strict", self.cookie.lower())
        self.assertNotIn("secure", self.cookie.lower())  # plain http on loopback
        code = console.login_code(self.S)
        self.assertEqual(client().get(f"/console/login/{code}").status_code, 303)
        self.assertEqual(client().get(f"/console/login/{code}").status_code, 403)  # used
        old = console.login_code(self.S)
        self.S.db.execute("update console_login set expires=? where code_hash=?", (time.time() - 1, h(old)))
        self.assertEqual(client().get(f"/console/login/{old}").status_code, 403)  # expired
        self.assertEqual(client().get("/console/login/made-up").status_code, 403)
        server.fails.clear()
        codes = [client().get("/console/login/bad").status_code for _ in range(12)]
        self.assertEqual(codes, [403] * 10 + [429] * 2)
        server.fails.clear()

    def test_cookie_required_and_tokens_do_not_cross(self):
        self.assertEqual(client().get("/console").status_code, 401)
        token = self.S.token_add("laptop")
        self.assertEqual(client().get("/console", headers={"Authorization": f"Bearer {token}"}).status_code, 401)
        self.assertEqual(self.c.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}).status_code, 401)
        self.assertEqual(self.c.get("/console").status_code, 200)

    def test_loopback_only(self):
        self.assertEqual(client("10.1.2.3").get("/console/login/x").status_code, 403)
        self.assertEqual(self.c.get("/console", headers={"X-Forwarded-For": "10.1.2.3"}).status_code, 403)
        self.assertEqual(self.c.get("/console", headers={"Host": "evil.example"}).status_code, 403)

    def test_csrf_and_origin(self):
        mid = self.S.add("keep me")
        self.assertEqual(self.c.post(f"/console/memories/{mid}/delete", data={}).status_code, 403)
        tok = csrf(self.c.get(f"/console/memories/{mid}").text)
        self.assertEqual(self.c.post(f"/console/memories/{mid}/delete", data={"csrf": tok},
                                     headers={"Origin": "http://evil.example"}).status_code, 403)
        self.assertIsNotNone(self.S.get(mid))
        self.assertEqual(self.c.post(f"/console/memories/{mid}/delete", data={"csrf": tok}, headers={"Origin": BASE}).status_code, 200)
        self.assertIsNone(self.S.get(mid))

    def test_xss_escaped(self):
        mid = self.S.add('<script>alert(1)</script><img src=x onerror=alert(2)>', category="<b>cat</b>")
        for path in ("/console", "/console/memories", f"/console/memories/{mid}"):
            r = self.c.get(path)
            self.assertNotIn("<script>alert", r.text); self.assertNotIn("<img src=x", r.text); self.assertNotIn("<b>cat", r.text)
            self.assertIn("&lt;script&gt;alert(1)", r.text)
            self.assertIn("default-src 'self'", r.headers["content-security-policy"])

    def test_edit_reads_back(self):
        mid = self.S.add("first draft", category="notes")
        tok = csrf(self.c.get(f"/console/memories/{mid}").text)
        r = self.c.post(f"/console/memories/{mid}/edit", data={"csrf": tok, "content": "second\r\ndraft", "category": "decision", "tags": "a, b"})
        self.assertIn("Read back from fleet.db: matches", r.text)
        m = self.S.get(mid)
        self.assertEqual((m["content"], m["category"], m["tags"]), ("second\ndraft", "decision", ["a", "b"]))
        self.assertEqual(self.S.db.execute("select actor from audit where event='update' order by seq desc").fetchone()[0], "console")

    def test_room_approve_and_held_share(self):
        tok = csrf(self.c.get("/console/rooms/gg").text)
        wrong = "000000" if self.check != "000000" else "111111"
        r = self.c.post("/console/rooms/gg/approve", data={"csrf": tok, "member": "bob", "code": wrong})
        self.assertIn("does not match", r.text)
        self.assertEqual({m["name"]: m["status"] for m in self.R.members("gg")}["bob"], "pending")
        self.c.post("/console/rooms/gg/approve", data={"csrf": tok, "member": "bob", "code": self.check})
        self.assertEqual({m["name"]: m["status"] for m in self.R.members("gg")}["bob"], "active")
        page = self.c.get("/console/rooms/gg").text
        self.assertIn(self.held, page); self.assertIn("def deploy():", page); self.assertIn("code category", page)
        r = self.c.post("/console/rooms/gg/share", data={"csrf": tok, "pending": self.held, "decision": "approve"})
        self.assertIn("Approved", r.text)
        self.assertEqual(self.R.db.execute("select status from pending where id=?", (self.held,)).fetchone()[0], "approved")
        self.assertTrue(self.R.db.execute("select 1 from memories where room='gg' and content like 'def deploy%'").fetchone())
        actors = {r[0] for r in self.R.db.execute("select actor from audit where event in ('approve','approve_fail','pending_approve')")}
        self.assertEqual(actors, {"console"})
        ok, _ = self.R.audit_verify(); self.assertTrue(ok)

    def test_invite_link_shown_once_and_settings_token(self):
        tok = csrf(self.c.get("/console/rooms/gg").text)
        r = self.c.post("/console/rooms/gg/invite", data={"csrf": tok, "member": "carol", "role": "reader"})
        self.assertRegex(r.text, r"http://127\.0\.0\.1:8910/join/[\w-]{20,}")
        self.assertNotRegex(self.c.get("/console/rooms/gg").text, r"/join/[\w-]{20,}")
        r = self.c.post("/console/settings/token-add", data={"csrf": tok, "machine": "desk"})
        self.assertRegex(r.text, r"hvm_f_[\w-]{20,}")
        self.assertNotIn("hvm_f_", self.c.get("/console/settings").text)


    def test_theme_switch_every_page(self):
        tok = csrf(self.c.get("/console").text)
        r = self.c.post("/console/theme", data={"csrf": tok, "theme": "dark", "back": "/console/audit"}, follow_redirects=False)
        self.assertEqual((r.status_code, r.headers["location"]), (303, "/console/audit"))
        self.c.cookies.set(console.THEME, "dark")
        for path in ("/console", "/console/memories", "/console/rooms", "/console/rooms/gg", "/console/audit", "/console/settings"):
            self.assertIn('data-theme="dark"', self.c.get(path).text, path)
        anon = client(); anon.cookies.set(console.THEME, "dark")
        self.assertIn('data-theme="dark"', anon.get("/console").text)  # signed-out page too
        r = self.c.post("/console/theme", data={"csrf": tok, "theme": "system", "back": "https://evil.example/"}, follow_redirects=False)
        self.assertEqual(r.headers["location"], "/console")  # never off-site
        self.c.cookies.delete(console.THEME)
        self.assertNotIn("data-theme", self.c.get("/console").text)  # system preference decides
        css = self.c.get("/console/style.css").text
        self.assertIn(":root[data-theme=dark]", css); self.assertIn(":root:not([data-theme=light])", css)
        self.assertEqual(self.c.post("/console/theme", data={"theme": "dark"}).status_code, 403)  # CSRF still required
        # no-referrer makes browsers send Origin: null on form POSTs, which the origin check refuses: every form breaks
        self.assertEqual(self.c.get("/console").headers["referrer-policy"], "same-origin")

    def test_form_address_and_plain_held_reasons(self):
        r = self.c.get("/console/rooms/gg/invite")
        self.assertEqual(r.status_code, 404); self.assertIn("created from the room page", r.text); self.assertIn('href="/console/rooms/gg"', r.text)
        self.assertIn("HaiveMind", self.c.get("/console/settings/token-add").text)
        page = self.c.get("/console/rooms/gg").text
        self.assertIn("wants to share a code memory", page); self.assertIn("It contains code", page)
        self.assertNotIn("category:code", page); self.assertNotIn('"content":', page)

    def test_owner_header_and_machine_in_settings(self):
        home = self.c.get("/console").text
        bar = home.split("</header>")[0]
        self.assertIn("Alex", bar); self.assertNotIn(socket.gethostname(), bar)  # the owner, not a machine name
        self.assertIn(socket.gethostname(), self.c.get("/console/settings").text)  # the machine name lives in Settings
        self.assertIn("Owner", console.layout("x", "", "", {"csrf": "c", "owner": "Owner"}).split("</header>")[0])

    def test_new_user_explanations(self):
        home = self.c.get("/console").text
        self.assertIn("shared memory for your AI agents", home); self.assertIn('href="/console/help"', home)
        r = self.c.get("/console/help"); self.assertEqual(r.status_code, 200)
        for need in ("Two surfaces", "Your agents", "This console", "Add a machine", "Share with someone else"):
            self.assertIn(need, r.text)
        self.assertEqual(client().get("/console/help").status_code, 401)  # help is for the signed-in owner
        st = self.c.get("/console/settings").text
        self.assertIn("haivemind connect", st); self.assertIn("legacy-", st); self.assertIn("carried over", st)

    def test_add_machine_shows_connect_line(self):
        tok = csrf(self.c.get("/console/settings").text)
        r = self.c.post("/console/settings/token-add", data={"csrf": tok, "machine": "studio"}, headers={"origin": BASE})
        self.assertEqual(r.status_code, 200)
        self.assertRegex(r.text, r"claude mcp add --transport http haivemind http://127\.0\.0\.1:8900/mcp --header")
        self.assertIn("On studio, in Claude Code", r.text)

    def test_memory_page_hides_raw_metadata(self):
        mid = self.S.add("a note", category="global", machine="m1")
        self.S.update(mid, "a note, edited", None, None, None, None, "m1")
        page = self.c.get(f"/console/memories/{mid}").text
        self.assertIn("<summary>Raw metadata</summary>", page)
        self.assertNotRegex(page, r"<dt>Metadata</dt>")
        self.assertNotIn("&quot;update_history&quot;", page.split("<summary>Raw metadata</summary>")[0])

    def test_audit_in_sentences(self):
        self.S.audit("token_add", None, "legacy-generic", machine="laptop")
        self.S.audit("console_login", None, "console")
        page = self.c.get("/console/audit").text
        self.assertIn("A machine token was added for laptop.", page); self.assertIn("Signed in to the console.", page)
        self.assertIn("generic (token carried over from 2.x)", page); self.assertIn("You, in this console", page)
        self.assertNotIn("<td class=\"mono muted\">{}</td>", page); self.assertNotIn(">{}<", page)  # no empty detail dumps
        self.assertIn("<summary>Raw</summary>", page)  # raw detail is folded away, not gone
        self.assertEqual(console.sentence("brand_new_event", None, {}), "Brand new event.")
        self.assertIn("bob opened an invite in gg.", page); self.assertNotIn("None", page.split("<main>")[1])

    def test_settings_policy_in_words_with_file_folded(self):
        page = self.c.get("/console/settings").text
        self.assertNotIn("<h3 class=\"mono\">/", page)  # no full path as a heading
        self.assertIn("<summary>Advanced: where the data lives</summary>", page)
        self.assertIn("Room gg", page)

    def test_tailscale_serve_owner_only(self):
        ts = {"host": "box.example.ts.net", "x-forwarded-for": "100.64.0.9"}
        anon = client()
        for who in ("someone@example.com", None):  # another tailnet user, or no identity (tagged node)
            hd = dict(ts, **({"tailscale-user-login": who} if who else {}))
            self.assertEqual(anon.get(f"/console/login/{console.login_code(self.S)}", headers=hd).status_code, 403, who)
        funnel = dict(ts, **{"tailscale-user-login": "owner@example.com", "tailscale-funnel-request": "?1"})
        self.assertEqual(anon.get("/console", headers=funnel).status_code, 403)
        self.assertEqual(client("100.64.0.9").get("/console", headers=dict(ts, **{"tailscale-user-login": "owner@example.com"})).status_code, 403)
        me = dict(ts, **{"tailscale-user-login": "owner@example.com"})
        r = anon.get(f"/console/login/{console.login_code(self.S)}", headers=me)
        self.assertEqual(r.status_code, 303); self.assertIn("secure", r.headers["set-cookie"].lower())
        c = client(); c.cookies.set(console.COOKIE, r.cookies[console.COOKIE])
        page = c.get("/console", headers=me); self.assertEqual(page.status_code, 200)
        tok = csrf(page.text)
        ok = c.post("/console/theme", data={"csrf": tok, "theme": "dark"}, headers=dict(me, origin="https://box.example.ts.net"))
        self.assertEqual(ok.status_code, 303)  # browser Origin is https through Serve
        bad = c.post("/console/theme", data={"csrf": tok, "theme": "dark"}, headers=dict(me, origin="https://evil.example"))
        self.assertEqual(bad.status_code, 403)
        self.assertEqual(c.get("/console", headers=ts).status_code, 403)  # session cookie alone does not get past the guard

if __name__ == "__main__":
    unittest.main()
