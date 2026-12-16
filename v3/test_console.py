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

class AuthenticatorSignIn(unittest.TestCase):
    """Sign in with a 6-digit authenticator code: off until a person sets it up, single use, locks after repeated misses."""
    @classmethod
    def setUpClass(cls):
        cls.S = fleet.Store(TMP + "/fleet-totp", vectors=False)
        cls.R = Rooms(TMP + "/rooms-totp")
        global APP
        APP = fleet.app(cls.S, fleet.RoomLink(TMP + "/rooms-totp", "http://127.0.0.1:9"), ["127.0.0.1:*"])

    def setUp(self):
        server.fails.clear()
        self.S.db.execute("delete from console_totp")

    def now_code(self, secret, off=0):
        return console.totp_at(secret, int(time.time() // console.TOTP_STEP) + off)

    def post(self, c, code):
        return c.post("/console/login", data={"code": code}, headers={"origin": "http://127.0.0.1:8900", "host": "127.0.0.1:8900"})

    def test_rfc6238_vector(self):
        import base64
        secret = base64.b32encode(b"12345678901234567890").decode()
        self.assertEqual(console.totp_at(secret, 59 // 30), "287082")  # RFC 6238 appendix B, SHA-1, T=59

    def test_off_by_default_and_no_default_code(self):
        if True:
            c = client()
            self.assertEqual(c.get("/console/login").status_code, 401)
            self.assertEqual(self.post(c, "000000").status_code, 401)
            self.assertEqual(c.get("/console").status_code, 401)
            self.assertIn("haivemind console", c.get("/console").text)

    def test_sign_in_works_once_and_sets_a_session(self):
        secret, uri = console.totp_setup(self.S)
        self.assertTrue(uri.startswith("otpauth://totp/") and secret in uri)
        if True:
            c = client()
            self.assertIn("6-digit", c.get("/console").text)
            code = self.now_code(secret)
            r = self.post(c, code)
            self.assertEqual(r.status_code, 303)
            self.assertIn("httponly", r.headers["set-cookie"].lower()); self.assertIn("samesite=strict", r.headers["set-cookie"].lower())
            c.cookies.set(console.COOKIE, r.cookies[console.COOKIE])
            self.assertEqual(c.get("/console").status_code, 200)
            self.assertEqual(self.post(client(), code).status_code, 403)  # the same code is spent
        self.assertTrue(self.S.db.execute("select 1 from audit where event='console_login'").fetchone())

    def test_clock_drift_one_step_only(self):
        secret, _ = console.totp_setup(self.S)
        self.assertEqual(self.post(client(), self.now_code(secret, 2)).status_code, 403)
        self.assertEqual(self.post(client(), self.now_code(secret, -1)).status_code, 303)

    def test_wrong_codes_lock_the_form_even_for_the_right_code(self):
        secret, _ = console.totp_setup(self.S)
        c = client()
        codes = [self.post(c, "123456").status_code for _ in range(console.TOTP_LOCK_AFTER)]
        self.assertEqual(codes, [403] * console.TOTP_LOCK_AFTER)
        locked = self.post(client(), self.now_code(secret))  # the right code is refused while locked
        self.assertEqual(locked.status_code, 429)
        self.assertNotIn("set-cookie", locked.headers)
        self.S.db.execute("update console_totp set locked=?", (time.time() - 1,))  # the lock runs out
        self.assertEqual(self.post(client(), self.now_code(secret)).status_code, 303)

    def test_new_setup_replaces_the_old_secret_and_off_removes_it(self):
        old, _ = console.totp_setup(self.S)
        new, _ = console.totp_setup(self.S)
        self.assertNotEqual(old, new)
        self.assertEqual(self.post(client(), self.now_code(old)).status_code, 403)
        self.assertTrue(console.totp_off(self.S))
        self.assertEqual(self.post(client(), self.now_code(new)).status_code, 401)
        self.assertFalse(console.totp_off(self.S))

    def test_only_loopback_and_same_origin_and_digits(self):
        secret, _ = console.totp_setup(self.S)
        self.assertEqual(self.post(client("10.1.2.3"), self.now_code(secret)).status_code, 403)  # not loopback, remote off
        r = client().post("/console/login", data={"code": self.now_code(secret)}, headers={"origin": "http://evil.example", "host": "127.0.0.1:8900"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.post(client(), "abcdef").status_code, 403)
        self.assertEqual(self.post(client(), "").status_code, 403)

    def signed_in(self):
        c = client()
        r = c.get(f"/console/login/{console.login_code(self.S)}")
        c.cookies.set(console.COOKIE, r.cookies[console.COOKIE])
        return c

    def test_enroll_from_the_browser_with_recovery_codes(self):
        c = self.signed_in()
        page = c.get("/console/settings").text
        self.assertIn("Set up an authenticator app", page)
        start = c.post("/console/settings/totp-start", data={"csrf": csrf(page)})
        secret = re.search(r'<pre class="once">([A-Z2-7]{32})</pre>', start.text).group(1)
        self.assertFalse(self.S.db.execute("select 1 from console_totp").fetchone())  # nothing stored until a code proves it
        form_csrf = csrf(start.text)
        bad = c.post("/console/settings/totp-confirm", data={"csrf": form_csrf, "secret": secret, "code": "000000"})
        self.assertIn("did not match", bad.text)
        self.assertFalse(self.S.db.execute("select 1 from console_totp").fetchone())
        forged = c.post("/console/settings/totp-confirm", data={"csrf": form_csrf, "secret": "A" * 31, "code": "123456"})
        self.assertIn("did not match", forged.text)
        ok = c.post("/console/settings/totp-confirm", data={"csrf": form_csrf, "secret": secret, "code": self.now_code(secret)})
        self.assertIn("recovery codes", ok.text)
        codes = re.findall(r"\b[a-z2-7]{4}-[a-z2-7]{4}-[a-z2-7]{4}\b", ok.text)
        self.assertEqual(len(codes), 8)
        self.assertEqual(self.post(client(), self.now_code(secret)).status_code, 403)  # the code that enrolled is spent
        self.assertEqual(self.post(client(), self.now_code(secret, 1)).status_code, 303)  # the next one signs in
        self.assertEqual(self.post(client(), codes[0]).status_code, 303)  # a recovery code signs in, no app
        self.assertEqual(self.post(client(), codes[0]).status_code, 403)  # once
        self.assertNotIn(codes[1], c.get("/console/settings").text)  # shown once; only a count remains
        self.assertIn("<strong>7</strong>", c.get("/console/settings").text)
        new = c.post("/console/settings/recovery-new", data={"csrf": csrf(c.get("/console/settings").text)})
        self.assertEqual(self.post(client(), codes[2]).status_code, 403)  # old set is dead
        self.assertEqual(len(re.findall(r"\b[a-z2-7]{4}-[a-z2-7]{4}-[a-z2-7]{4}\b", new.text)), 8)

    def test_turn_off_asks_first_and_signed_out_cannot_enroll(self):
        console.totp_setup(self.S)
        c = self.signed_in()
        t = csrf(c.get("/console/settings").text)
        ask = c.post("/console/settings/totp-off", data={"csrf": t})
        self.assertIn("Turn off", ask.text)
        self.assertTrue(self.S.db.execute("select 1 from console_totp").fetchone())
        self.assertEqual(client().post("/console/settings/totp-start", data={"csrf": t}).status_code, 401)
        c.post("/console/settings/totp-off", data={"csrf": t, "sure": "yes"})
        self.assertFalse(self.S.db.execute("select 1 from console_totp").fetchone())

    def test_recovery_codes_share_the_lockout(self):
        secret, _ = console.totp_setup(self.S)
        good = console.recovery_codes(self.S)[0]
        for _ in range(console.TOTP_LOCK_AFTER):
            self.post(client(), "aaaa-bbbb-cccc")
        self.assertEqual(self.post(client(), good).status_code, 429)

    def test_tailscale_auto_sign_in_needs_the_serve_socket(self):
        me = {"host": "127.0.0.1:8900", "tailscale-user-login": "owner@example.com"}
        mk = lambda auto, sock: fleet.app(self.S, fleet.RoomLink(TMP + "/rooms-totp", "http://127.0.0.1:9"), ["127.0.0.1:*"],
                                          console_tailscale_users=("owner@example.com",), tailscale_auto=auto, tailscale_socket=sock)
        serve = lambda: client(server.SERVE_PEER)  # what tailsock marks a connection from tailscaled
        global APP
        APP = mk(True, False)  # auto without the socket does nothing, even for a request that looks like Serve
        self.assertEqual(serve().get("/console", headers=me).status_code, 403)
        APP = mk(False, True)  # socket without auto: Serve is believed for the old one-time-link login, no auto sign-in
        self.assertEqual(serve().get("/console", headers=me).status_code, 401)
        APP = mk(False, True)
        self.assertIn("owner@example.com", serve().get("/console", headers=me).text)  # the trial page names who Serve saw
        self.assertNotIn("Tailscale Serve says", client().get("/console", headers={"host": "127.0.0.1:8900"}).text)
        APP = mk(True, True)
        r = serve().get("/console", headers=me)
        self.assertEqual(r.status_code, 303); self.assertIn(console.COOKIE, r.cookies)
        self.assertEqual(serve().get("/console", headers=dict(me, **{"tailscale-user-login": "someone@example.com"})).status_code, 403)
        self.assertEqual(serve().get("/console", headers=dict(me, **{"tailscale-funnel-request": "?1"})).status_code, 403)
        self.assertEqual(client("unix-other").get("/console", headers=me).status_code, 403)  # a non-root local connection to the socket
        # the old hole: a local program on the loopback port forging the header
        self.assertEqual(client().get("/console", headers=me).status_code, 403)
        lh = dict(me, host="localhost")  # what Serve sends over the socket
        self.assertEqual(serve().get("/console", headers=lh).status_code, 303)
        self.assertEqual(client().get("/console", headers=dict(lh, **{"tailscale-user-login": "x"})).status_code, 403)  # bare localhost not accepted from TCP
        self.assertEqual(client().get("/console", headers={"host": "localhost"}).status_code, 403)
        self.assertEqual(serve().get("/console", headers=dict(me, host="evil.example")).status_code, 403)
        self.assertEqual(client().get("/console", headers={"host": "127.0.0.1:8900"}).status_code, 401)  # plain loopback still reaches the sign-in page
        self.assertEqual(client("100.64.0.9").get("/console", headers=me).status_code, 403)

    def test_real_unix_socket_marks_only_root_as_serve(self):
        import asyncio, httpx, os, threading, uvicorn
        from haivemind import tailsock
        app = fleet.app(self.S, fleet.RoomLink(TMP + "/rooms-totp", "http://127.0.0.1:9"), ["127.0.0.1:*"],
                        console_tailscale_users=("owner@example.com",), tailscale_auto=True, tailscale_socket=True)
        threads = []

        async def spy(scope, receive, send):
            if scope["type"] == "http":
                threads.append(threading.get_ident())
            await app(scope, receive, send)

        path = tempfile.mkdtemp(prefix="hvm-sock-") + "/ts.sock"
        me = {"host": "127.0.0.1:8900", "tailscale-user-login": "owner@example.com"}
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        main = uvicorn.Server(uvicorn.Config(spy, host="127.0.0.1", port=port, log_level="warning", proxy_headers=False))
        loop = threading.Thread(target=lambda: asyncio.run(tailsock.both(main, spy, path)), daemon=True)
        old = tailsock.TRUSTED_UID
        try:
            loop.start()
            for _ in range(200):
                if main.started:
                    break
                time.sleep(0.05)
            self.assertTrue(main.started)
            self.assertEqual(oct(os.stat(path).st_mode & 0o777), "0o600")
            sock = httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://127.0.0.1:8900")
            call = lambda: sock.get("/console", headers=me, follow_redirects=False)
            tailsock.TRUSTED_UID = os.getuid() + 1  # we are not "tailscaled": refused
            self.assertEqual(call().status_code, 403)
            sock.close(); sock = httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://127.0.0.1:8900")
            tailsock.TRUSTED_UID = os.getuid()  # now we are
            self.assertEqual(call().status_code, 303)
            self.assertEqual(sock.post("/mcp", json={}, headers={"host": "127.0.0.1:8900"}).status_code, 404)  # console only
            httpx.get(f"http://127.0.0.1:{port}/console")
            self.assertEqual(len(set(threads)), 1, "both listeners must share one thread: one sqlite connection")
        finally:
            tailsock.TRUSTED_UID = old
            main.should_exit = True
            loop.join(10)
        self.assertFalse(loop.is_alive())
        open(path + ".x", "w").close()
        with self.assertRaises(RuntimeError):
            asyncio.run(tailsock.both(main, app, path + ".x"))  # not a socket: never deleted
        self.assertTrue(os.path.exists(path + ".x"))

    def test_secret_never_shown_by_the_console(self):
        secret, _ = console.totp_setup(self.S)
        if True:
            c = client()
            for path in ("/console", "/console/login"):
                self.assertNotIn(secret, c.get(path).text)


class Authenticator:
    """A software passkey: makes the registration and sign-in messages a browser would, so the server side can be checked."""
    def __init__(self, origin):
        from cryptography.hazmat.primitives.asymmetric import ec
        self.ec, self.origin = ec, origin
        self.key = ec.generate_private_key(ec.SECP256R1())
        self.cred = os.urandom(32)
        self.count = 0

    @staticmethod
    def cbor(v):
        def head(major, n):
            if n < 24: return bytes([major << 5 | n])
            if n < 256: return bytes([major << 5 | 24, n])
            return bytes([major << 5 | 25]) + n.to_bytes(2, "big")
        if isinstance(v, int): return head(0, v) if v >= 0 else head(1, -1 - v)
        if isinstance(v, bytes): return head(2, len(v)) + v
        if isinstance(v, str): return head(3, len(v.encode())) + v.encode()
        if isinstance(v, dict): return head(5, len(v)) + b"".join(Authenticator.cbor(k) + Authenticator.cbor(x) for k, x in v.items())
        raise TypeError(v)

    def client(self, kind, challenge, origin=None):
        import json
        return json.dumps({"type": kind, "challenge": challenge, "origin": origin or self.origin, "crossOrigin": False}).encode()

    def auth_data(self, rp, flags, attested=False):
        import hashlib
        pub = self.key.public_key().public_numbers()
        ad = hashlib.sha256(rp.encode()).digest() + bytes([flags]) + self.count.to_bytes(4, "big")
        if attested:
            cose = self.cbor({1: 2, 3: -7, -1: 1, -2: pub.x.to_bytes(32, "big"), -3: pub.y.to_bytes(32, "big")})
            ad += bytes(16) + len(self.cred).to_bytes(2, "big") + self.cred + cose
        return ad

    def register(self, challenge, rp, flags=0x45, origin=None):
        from haivemind.passkey import b64u
        att = self.cbor({"fmt": "none", "attStmt": {}, "authData": self.auth_data(rp, flags, True)})
        return {"clientDataJSON": b64u(self.client("webauthn.create", challenge, origin)), "attestationObject": b64u(att), "name": "Test phone"}

    def sign_in(self, challenge, rp, flags=0x05, origin=None, count=None):
        import hashlib
        from cryptography.hazmat.primitives import hashes
        from haivemind.passkey import b64u
        self.count = self.count + 1 if count is None else count
        cd = self.client("webauthn.get", challenge, origin)
        ad = self.auth_data(rp, flags)
        sig = self.key.sign(ad + hashlib.sha256(cd).digest(), self.ec.ECDSA(hashes.SHA256()))
        return {"id": b64u(self.cred), "clientDataJSON": b64u(cd), "authenticatorData": b64u(ad), "signature": b64u(sig)}


class Passkeys(unittest.TestCase):
    ORIGIN = "https://box.example.ts.net:28900"
    RP = "box.example.ts.net"

    @classmethod
    def setUpClass(cls):
        global APP
        cls.S = fleet.Store(TMP + "/fleet-pk", vectors=False)
        cls.R = Rooms(TMP + "/rooms-pk")
        APP = fleet.app(cls.S, fleet.RoomLink(TMP + "/rooms-pk", "http://127.0.0.1:9"), ["127.0.0.1:*", "box.example.ts.net"],
                        console_origins=(cls.ORIGIN,))

    def setUp(self):
        global APP
        APP = self.__class__.app = APP
        server.fails.clear()
        self.S.db.execute("delete from console_passkey"); self.S.db.execute("delete from console_challenge")

    def hdr(self, origin=None):
        return {"host": "127.0.0.1:8900", "origin": origin or self.ORIGIN}

    def owner(self):
        c = client()
        r = c.get(f"/console/login/{console.login_code(self.S)}")
        c.cookies.set(console.COOKIE, r.cookies[console.COOKIE])
        return c

    def enroll(self, auth=None):
        import json
        auth = auth or Authenticator(self.ORIGIN)
        c = self.owner()
        csrf_t = csrf(c.get("/console/settings").text)
        o = c.post("/console/passkey/register-begin", data={"csrf": csrf_t}, headers=self.hdr()).json()
        self.assertEqual(o["rpId"], self.RP)
        r = c.post("/console/passkey/register-finish", data={"csrf": csrf_t, "data": json.dumps(auth.register(o["challenge"], self.RP))}, headers=self.hdr())
        return auth, r, o

    def login(self, auth, **kw):
        import json
        c = client()
        o = c.post("/console/login/passkey/begin", headers=self.hdr()).json()
        data = auth.sign_in(o["challenge"], self.RP, **kw)
        return c.post("/console/login/passkey/finish", data={"data": json.dumps(data)}, headers=self.hdr()), o

    def test_off_without_origins(self):
        APP2 = fleet.app(self.S, fleet.RoomLink(TMP + "/rooms-pk", "http://127.0.0.1:9"), ["127.0.0.1:*"])
        c = TestClient(APP2, base_url=BASE, client=("127.0.0.1", 5), follow_redirects=False)
        self.assertEqual(c.post("/console/login/passkey/begin", headers=self.hdr()).status_code, 400)

    def test_enroll_then_sign_in(self):
        auth, r, _ = self.enroll()
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual(self.S.db.execute("select count(*) from console_passkey").fetchone()[0], 1)
        page = client().get("/console").text
        self.assertIn("Sign in with a passkey", page)
        r, _ = self.login(auth)
        self.assertEqual(r.status_code, 200, r.text)
        self.assertIn(console.COOKIE, r.cookies)
        c = client(); c.cookies.set(console.COOKIE, r.cookies[console.COOKIE])
        self.assertEqual(c.get("/console").status_code, 200)
        self.assertIn("passkey", c.get("/console/audit").text.lower())

    def test_refuses_the_wrong_things(self):
        import json
        auth, _, _ = self.enroll()
        # unverified user (no UV flag), wrong site, wrong origin, bad signature, replayed challenge, other key
        self.assertEqual(self.login(auth, flags=0x01)[0].status_code, 403)
        c = client(); o = c.post("/console/login/passkey/begin", headers=self.hdr()).json()
        good = auth.sign_in(o["challenge"], self.RP)
        self.assertEqual(c.post("/console/login/passkey/finish", data={"data": json.dumps(dict(good, signature=good["signature"][:-4] + "AAAA"))}, headers=self.hdr()).status_code, 403)
        o = c.post("/console/login/passkey/begin", headers=self.hdr()).json()
        self.assertEqual(c.post("/console/login/passkey/finish", data={"data": json.dumps(auth.sign_in(o["challenge"], "evil.example"))}, headers=self.hdr()).status_code, 403)
        o = c.post("/console/login/passkey/begin", headers=self.hdr()).json()
        self.assertEqual(c.post("/console/login/passkey/finish", data={"data": json.dumps(auth.sign_in(o["challenge"], self.RP, origin="https://evil.example"))}, headers=self.hdr()).status_code, 403)
        o = c.post("/console/login/passkey/begin", headers=self.hdr()).json()
        data = auth.sign_in(o["challenge"], self.RP)
        self.assertEqual(c.post("/console/login/passkey/finish", data={"data": json.dumps(data)}, headers=self.hdr()).status_code, 200)
        self.assertEqual(c.post("/console/login/passkey/finish", data={"data": json.dumps(data)}, headers=self.hdr()).status_code, 403)  # challenge spent
        stranger = Authenticator(self.ORIGIN)
        o = c.post("/console/login/passkey/begin", headers=self.hdr()).json()
        self.assertEqual(c.post("/console/login/passkey/finish", data={"data": json.dumps(stranger.sign_in(o["challenge"], self.RP))}, headers=self.hdr()).status_code, 403)
        # a counter that goes backwards means a cloned key
        self.assertEqual(self.login(auth, count=1)[0].status_code, 403)
        # begin from an address that is not in console_origins
        self.assertEqual(c.post("/console/login/passkey/begin", headers=self.hdr("https://evil.example")).status_code, 400)

    def test_challenge_expires(self):
        import json
        auth, _, _ = self.enroll()
        c = client(); o = c.post("/console/login/passkey/begin", headers=self.hdr()).json()
        self.S.db.execute("update console_challenge set expires=?", (time.time() - 1,))
        self.assertEqual(c.post("/console/login/passkey/finish", data={"data": json.dumps(auth.sign_in(o["challenge"], self.RP))}, headers=self.hdr()).status_code, 403)

    def test_registration_needs_a_signed_in_owner_and_user_verification(self):
        import json
        auth = Authenticator(self.ORIGIN)
        self.assertEqual(client().post("/console/passkey/register-begin", data={"csrf": "x"}, headers=self.hdr()).status_code, 401)
        c = self.owner(); t = csrf(c.get("/console/settings").text)
        o = c.post("/console/passkey/register-begin", data={"csrf": t}, headers=self.hdr()).json()
        weak = c.post("/console/passkey/register-finish", data={"csrf": t, "data": json.dumps(auth.register(o["challenge"], self.RP, flags=0x41))}, headers=self.hdr())
        self.assertEqual(weak.status_code, 400)  # not user-verified
        self.assertEqual(self.S.db.execute("select count(*) from console_passkey").fetchone()[0], 0)
        o = c.post("/console/passkey/register-begin", data={"csrf": t}, headers=self.hdr()).json()
        self.assertEqual(c.post("/console/passkey/register-finish", data={"csrf": "wrong", "data": json.dumps(auth.register(o["challenge"], self.RP))}, headers=self.hdr()).status_code, 403)
        self.assertEqual(c.post("/console/passkey/register-finish", data={"csrf": t, "data": "{not json"}, headers=self.hdr()).status_code, 400)

    def test_settings_lists_and_removes(self):
        auth, _, _ = self.enroll()
        c = self.owner(); page = c.get("/console/settings").text
        self.assertIn("Test phone", page)
        cid = re.search(r'name="id" value="([^"]+)"', page).group(1)
        t = csrf(page)
        ask = c.post("/console/settings/passkey-remove", data={"csrf": t, "id": cid})
        self.assertEqual(self.S.db.execute("select count(*) from console_passkey").fetchone()[0], 1)
        c.post("/console/settings/passkey-remove", data={"csrf": t, "id": cid, "sure": "yes"})
        self.assertEqual(self.S.db.execute("select count(*) from console_passkey").fetchone()[0], 0)
        self.assertEqual(client().post("/console/login/passkey/begin", headers=self.hdr()).status_code, 400)  # none left to sign in with

    def test_cbor_rejects_junk(self):
        from haivemind.passkey import cbor, PasskeyError
        for bad in (b"", b"\xff", b"\x5f", b"\x59\xff\xff", b"\x81" * 20 + b"\x00"):
            with self.assertRaises(PasskeyError):
                cbor(bad)


if __name__ == "__main__":
    unittest.main()
