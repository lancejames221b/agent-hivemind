"""One runnable check for pairing a new machine: python -m unittest -v test_join. Scratch dirs only.
Machines are real `haivemind join` processes with their own HOME; approvals are typed into a real pseudo-terminal."""
import contextlib, io, json, os, pty, re, select, shutil, socket, stat, subprocess, sys, tempfile, time, unittest
from pathlib import Path
from unittest.mock import patch

TMP = Path(tempfile.mkdtemp(prefix="hvm-join-test-"))
os.environ["HAIVEMIND_ROOMS_URL"] = "http://127.0.0.1:8910"

from starlette.testclient import TestClient  # noqa: E402
from haivemind import cli, console, fleet, join, pair, server, sign  # noqa: E402
from test_console import Authenticator  # noqa: E402

HERE = Path(__file__).resolve().parent
TOKEN_RX = r"hvm_f_[\w-]+"


def cmd(*a):
    return [sys.executable, "-c", "import sys; from haivemind.cli import main; sys.exit(main())", *a]


def env(home, **kw):
    base = {k: v for k, v in os.environ.items() if not k.startswith(("HAIVEMIND", "XDG_", "HERMES", "CLAUDE", "CODEX", "PI_"))}
    return base | {"HOME": str(home), "PYTHONPATH": str(HERE), "HAIVEMIND_HOME": str(home / "data"), "HAIVEMIND_ROOMS_DIR": str(home / "rooms")} | kw


def at_terminal(args, e, typed=""):
    """Run a command on a pseudo-terminal, like a person would. -> (output, exit code)"""
    pid, fd = pty.fork()
    if not pid:
        os.chdir(HERE); os.execvpe(args[0], args, e)
    if typed:
        os.write(fd, typed.encode())
    out, end = b"", time.time() + 30
    while time.time() < end:
        if select.select([fd], [], [], 0.2)[0]:
            try:
                got = os.read(fd, 4096)
            except OSError:
                break
            if not got:
                break
            out += got
    os.close(fd)
    return out.decode(), os.waitstatus_to_exitcode(os.waitpid(pid, 0)[1])


class EndToEnd(unittest.TestCase):
    """A server process, two machines, one person."""
    @classmethod
    def setUpClass(cls):
        cls.srv_home = TMP / "server"; cls.srv_home.mkdir()
        cls.env = env(cls.srv_home)
        subprocess.run(cmd("init", "--machine", "server"), env=cls.env, cwd=HERE, check=True, capture_output=True)
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]
        conf = cls.srv_home / "data" / "config.toml"
        conf.write_text(conf.read_text().replace("127.0.0.1:8900", f"127.0.0.1:{port}").replace("vectors = true", "vectors = false"))
        cls.url = f"http://127.0.0.1:{port}"
        cls.log = open(TMP / "server.log", "w")
        cls.srv = subprocess.Popen(cmd("serve"), env=cls.env, cwd=HERE, stdout=cls.log, stderr=cls.log)
        for _ in range(200):
            if cli.health(f"127.0.0.1:{port}"):
                break
            assert cls.srv.poll() is None, "server died"
            time.sleep(0.1)
        cls.S = fleet.Store(cls.srv_home / "data", vectors=False)

    @classmethod
    def tearDownClass(cls):
        cls.srv.terminate(); cls.srv.wait(); cls.log.close()

    def machine(self, name, *more, **kw):
        home = TMP / name; home.mkdir(exist_ok=True)
        p = subprocess.Popen(cmd("join", self.url, "--machine", name, *more), env=env(home, **kw), cwd=HERE, stdin=subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        self.addCleanup(lambda: (p.poll() is None and p.kill(), p.wait(), p.stdout.close()))
        head = ""
        while "Waiting..." not in head:
            line = p.stdout.readline()
            self.assertTrue(line, "join ended early: " + head)
            head += line
        return p, home, head, re.search(r"code:\s+(\S+)", head).group(1), re.search(r"fingerprint:\s+(\S+)", head).group(1)

    def person(self, *a, typed=""):
        return at_terminal(cmd(*a), self.env, typed)

    def test_two_machines_join_and_sign(self):
        a, b = self.machine("laptop"), self.machine("desktop")
        self.assertNotEqual((a[3], a[4]), (b[3], b[4]))
        out, _ = self.person("approve")
        self.assertIn(a[4], out); self.assertIn(b[4], out); self.assertNotIn(a[3], out)
        for (p, home, head, code, fp), name in ((b, "desktop"), (a, "laptop")):
            out, rc = self.person("approve", code, typed="y\n")
            self.assertEqual(rc, 0, out); self.assertIn(name, out); self.assertIn(fp, out)
            rest = p.communicate(timeout=30)[0]
            self.assertEqual(p.returncode, 0, rest)
            f = home / ".config/haivemind/client.json"
            c = json.loads(f.read_text())
            self.assertEqual((c["machine"], c["device_machine"]), (name, name))
            for x in (f, home / f".config/haivemind/keys/{name}.ed25519"):
                self.assertEqual(stat.S_IMODE(x.stat().st_mode), 0o600)
            self.assertNotRegex(head + rest + out, TOKEN_RX)  # on neither screen
            mid = sign.store_signed_memory(self.url, c["token"], c["device_machine"], f"hello from {name}", "global", key_dir=f.parent / "keys")
            m = self.S.get(mid)
            self.assertEqual((m["signature_status"], m["device"]), ("verified", name))
            raw = b"".join(x.read_bytes() for x in (self.srv_home / "data").glob("fleet.db*"))
            self.assertNotIn(c["token"].encode(), raw); self.assertNotIn(code.replace("-", "").encode(), raw)
            # the same code again
            out, rc = self.person("approve", code, typed="y\n")
            self.assertNotEqual(rc, 0); self.assertIn("already used", out)
        self.assertTrue(self.S.audit_verify()[0])
        self.assertIn("already joined", subprocess.run(cmd("join", self.url, "--machine", "laptop"), env=env(TMP / "laptop"), cwd=HERE,
                                                       capture_output=True, text=True, stdin=subprocess.DEVNULL).stdout)

    def test_denied(self):
        p, home, _, code, _ = self.machine("denied-box")
        self.assertIn("denied denied-box", self.person("deny", code)[0])
        self.assertIn("denied this machine", p.communicate(timeout=30)[0]); self.assertNotEqual(p.returncode, 0)
        self.refused_everything("denied-box", home)
        self.assertIn("already used", self.person("approve", code, typed="y\n")[0])

    def test_saying_no_leaves_it_waiting_then_expiry(self):
        p, home, _, code, _ = self.machine("slow-box")
        self.assertIn("not approved", self.person("approve", code, typed="n\n")[0])
        self.assertIsNone(p.poll())
        self.S.db.execute("update pairing set expires=? where machine='slow-box'", (time.time() - 1,))
        self.assertIn("expired", p.communicate(timeout=30)[0]); self.assertNotEqual(p.returncode, 0)
        self.assertIn("expired", self.person("approve", code, typed="y\n")[0])
        self.refused_everything("slow-box", home)

    def test_wrong_code_and_no_terminal(self):
        p, home, _, code, _ = self.machine("wrong-box")
        wrong = "2222-2222"
        out, rc = self.person("approve", wrong, typed="y\n")
        self.assertNotEqual(rc, 0); self.assertIn("no machine is waiting", out)
        for act in ("approve", "deny"):  # an agent's shell: no terminal, so refused even with the right code
            r = subprocess.run(cmd(act, code), env=self.env, cwd=HERE, input="y\n", capture_output=True, text=True)
            self.assertNotEqual(r.returncode, 0); self.assertIn("person at a terminal", r.stderr)
        self.assertIsNone(p.poll())
        self.refused_everything("wrong-box", home)

    def refused_everything(self, name, home):
        self.assertFalse((home / ".config/haivemind/client.json").exists())
        self.assertNotIn(name, [t["machine"] for t in self.S.tokens()] + [k["machine"] for k in self.S.device_keys()])


class Client:
    """A machine driven by hand, for the things a well-behaved client never does."""
    def __init__(self, http, name="box", host="127.0.0.1:8900"):
        self.http, self.name, self.host = http, name, host
        self.dir = Path(tempfile.mkdtemp(dir=TMP))
        sign.generate_device_key(name, key_dir=self.dir)
        self.priv = sign.load_device_private_key(name, key_dir=self.dir); self.pub = sign.public_key_b64(self.priv)

    def signed(self, action, **f):
        return f | {"server": self.host, "sig": sign.sign_pair(self.priv, action, server=self.host, **f)}

    def ask(self, **kw):
        r = self.http.post("/pair/request", json=self.signed("request", machine=self.name, pubkey=self.pub) | kw)
        if r.status_code == 200:
            self.id, self.code = r.json()["id"], r.json()["code"]
        return r

    def collect(self, **kw):
        return self.http.post("/pair/collect", json=self.signed("collect", id=self.id) | kw)


class Protocol(unittest.TestCase):
    ORIGIN = "https://box.example.ts.net:28900"; RP = "box.example.ts.net"

    @classmethod
    def setUpClass(cls):
        cls.S = fleet.Store(TMP / "proto", vectors=False)
        cls.app = fleet.app(cls.S, fleet.RoomLink(TMP / "proto-rooms", "http://127.0.0.1:9"), ["127.0.0.1:*", "box.example.ts.net"],
                            console_origins=(cls.ORIGIN,))

    def setUp(self):
        for t in (pair.asks, pair.collects, server.fails):
            t.clear()
        for t in ("pairing", "tokens", "device_keys", "audit", "console_passkey"):
            self.S.db.execute(f"delete from {t}")

    def http(self, addr="127.0.0.1"):
        return TestClient(self.app, base_url="http://127.0.0.1:8900", client=(addr, 5), follow_redirects=False)

    def approve(self, c):
        return pair.approve(self.S, pair.find(self.S, c.code, "person")["id"], "person")

    def machines(self):
        return [t["machine"] for t in self.S.tokens()], [k["machine"] for k in self.S.device_keys()]

    def test_lost_answer_can_be_collected_again_until_first_use(self):
        c = Client(self.http()); c.ask()
        self.assertEqual(c.collect().json(), {"status": "waiting"}); self.assertEqual(self.machines(), ([], []))
        self.approve(c); self.assertEqual(self.machines(), ([], []))  # nothing exists until the machine collects
        one, two = c.collect().json()["token"], c.collect().json()["token"]
        self.assertIsNone(self.S.resolve(one)); self.assertEqual(self.S.resolve(two), {"machine": "box"})
        self.assertEqual(c.collect().json(), {"status": "used"}); self.assertEqual(self.S.resolve(two), {"machine": "box"})

    def test_only_the_key_holder_collects(self):
        c, thief = Client(self.http()), Client(self.http()); c.ask(); self.approve(c)
        thief.id = c.id
        self.assertEqual(thief.collect().status_code, 404)
        self.assertEqual(c.collect(sig="AAAA").status_code, 404); self.assertEqual(c.collect(id="nope").status_code, 404)
        self.assertEqual(self.machines(), ([], []))
        self.assertEqual(c.collect().json()["status"], "approved")

    def test_request_must_be_signed_for_this_server_by_that_key(self):
        c, other = Client(self.http()), Client(self.http())
        self.assertEqual(c.ask(pubkey=other.pub).status_code, 403); self.assertEqual(c.ask(machine="jen").status_code, 403)
        self.assertEqual(Client(self.http(), host="evil.example").ask().status_code, 403)
        for bad in ({"machine": "../x"}, {"machine": "a\n"}, {"machine": ""}, {"pubkey": "AAAA"}, {"pubkey": "é"}, {"machine": 5}, {"sig": None}):
            pair.asks.clear()
            self.assertEqual(c.ask(**bad).status_code, 400, bad)
        self.assertEqual(pair.waiting(self.S), [])
        c.id = "\ud800"; self.assertEqual(c.http.post("/pair/collect", content=json.dumps({"id": c.id, "server": c.host, "sig": "x"}),
                                                      headers={"content-type": "application/json"}).status_code, 400)

    def test_browsers_funnel_and_big_bodies_are_refused(self):
        c, h = Client(self.http()), self.http()
        good = c.signed("request", machine="box", pubkey=c.pub)
        for hd in ({"origin": "http://127.0.0.1:8900"}, {"tailscale-funnel-request": "?1"}, {"host": "evil.example"}):
            self.assertEqual(h.post("/pair/request", json=good, headers=hd).status_code, 403, hd)
        self.assertEqual(h.post("/pair/request", content=json.dumps(good), headers={"content-type": "text/plain"}).status_code, 415)
        self.assertEqual(h.post("/pair/request", json=good | {"x": "y" * 5000}).status_code, 413)
        self.assertEqual(h.post("/pair/request", content=iter([b"{}"]), headers={"content-type": "application/json"}).status_code, 413)

    def test_rate_limits_and_cap(self):
        codes = [Client(self.http(), f"m{i}").ask().status_code for i in range(6)]
        self.assertEqual(codes, [200] * 5 + [429])
        pair.asks.clear()
        self.assertEqual(Client(self.http(), "m9").ask().status_code, 429)  # five already waiting from here
        self.assertEqual(Client(self.http("10.0.0.2"), "m9").ask().status_code, 200)  # others are not locked out
        c = Client(self.http("10.0.0.3")); c.id = "nope"
        self.assertEqual([c.collect().status_code for _ in range(12)], [404] * 10 + [429] * 2)

    def test_asking_again_kills_the_old_code(self):
        c = Client(self.http()); c.ask(); old = c.code; c.ask()
        with self.assertRaisesRegex(ValueError, "no machine"):
            pair.find(self.S, old, "person")
        self.assertEqual(pair.find(self.S, c.code.lower().replace("-", " "), "person")["machine"], "box")

    def test_ten_wrong_codes_close_approving_for_a_while(self):
        c = Client(self.http()); c.ask()
        for _ in range(10):
            with self.assertRaisesRegex(ValueError, "no machine"):
                pair.find(self.S, "2222-2222", "person")
        with self.assertRaisesRegex(ValueError, "too many"):
            pair.find(self.S, c.code, "person")
        self.S.db.execute("update audit set ts=ts-601")
        self.assertEqual(self.approve(c), "box")

    def test_never_replaces_an_existing_machine(self):
        c = Client(self.http()); c.ask(); tok = self.S.token_add("box")
        with self.assertRaisesRegex(ValueError, "already has a token"):
            self.approve(c)
        self.S.token_revoke("box"); self.S.device_key_add("box", Client(None).pub)
        with self.assertRaisesRegex(ValueError, "different signing key"):
            self.approve(c)
        self.S.db.execute("delete from device_keys"); self.S.device_key_add("box", c.pub); self.S.device_key_revoke("box")
        with self.assertRaisesRegex(ValueError, "revoked"):
            self.approve(c)
        self.S.db.execute("delete from device_keys"); self.approve(c)
        self.S.token_add("box")  # taken between the approval and the collection
        self.assertEqual(c.collect().json()["status"], "refused"); self.assertEqual(self.machines(), (["box"], []))
        self.assertIsNone(self.S.resolve(tok))

    def test_approval_expires_and_key_survives_a_revoked_token(self):
        c = Client(self.http()); c.ask(); self.approve(c)
        self.S.db.execute("update pairing set expires=?", (time.time() - 1,))
        self.assertEqual(c.collect().json(), {"status": "expired"}); self.assertEqual(self.machines(), ([], []))
        c.ask(); self.approve(c); c.collect(); self.S.token_revoke("box")
        c.ask(); self.approve(c)  # same machine, same key, after its token was revoked
        self.assertEqual(c.collect().json()["status"], "approved")

    def test_pairing_can_be_turned_off(self):
        off = fleet.app(self.S, fleet.RoomLink(TMP / "proto-rooms", "http://127.0.0.1:9"), ["127.0.0.1:*"], pairing=False)
        self.assertEqual(Client(TestClient(off, base_url="http://127.0.0.1:8900")).ask().status_code, 404)

    # ---------- console ----------
    def owner(self):
        c = self.http(); c.headers["origin"] = self.ORIGIN
        c.cookies.set(console.COOKIE, c.get(f"/console/login/{console.login_code(self.S)}").cookies[console.COOKIE])
        return c, re.search(r'name="csrf" value="([^"]+)"', c.get("/console").text).group(1)

    def enroll(self, c, t):
        a = Authenticator(self.ORIGIN)
        o = c.post("/console/passkey/register-begin", data={"csrf": t}).json()
        self.assertEqual(c.post("/console/passkey/register-finish", data={"csrf": t, "data": json.dumps(a.register(o["challenge"], self.RP))}).status_code, 200)
        return a

    def test_console_approval_needs_a_fresh_passkey_for_that_machine(self):
        m, n = Client(self.http(), "phone"), Client(self.http(), "tablet"); m.ask(); n.ask()
        c, t = self.owner()
        page = c.get("/console").text
        self.assertIn("haivemind approve", page); self.assertNotIn("data-passkey-pair", page)  # no passkey yet: terminal only
        a = self.enroll(c, t)
        page = c.get("/console").text
        for x in (m, n):
            self.assertIn(x.name, page); self.assertIn(sign.fingerprint(x.pub), page); self.assertNotIn(x.code, page)
        ids = {r["machine"]: str(r["id"]) for r in pair.waiting(self.S)}

        def begin(name, code, **kw):
            return c.post("/console/pair/begin", data={"csrf": t, "id": ids[name], "code": code} | kw)

        def finish(name, ch, **kw):
            return c.post("/console/pair/finish", data={"csrf": t, "id": ids[name], "data": json.dumps(a.sign_in(ch, self.RP, **kw))})
        self.assertEqual(begin("phone", "2222-2222").status_code, 403); self.assertEqual(begin("phone", n.code).status_code, 403)
        self.assertEqual(begin("phone", m.code, csrf="x").status_code, 403)
        self.assertEqual(self.http().post("/console/pair/begin", data={"id": ids["phone"], "code": m.code}).status_code, 401)
        self.assertEqual(finish("tablet", begin("phone", m.code).json()["challenge"]).status_code, 403)  # a touch for one is not a touch for the other
        login = c.post("/console/login/passkey/begin").json()["challenge"]
        self.assertEqual(finish("phone", login).status_code, 403)
        self.assertEqual(finish("phone", begin("phone", m.code).json()["challenge"], flags=0x01).status_code, 403)
        self.assertEqual(m.collect().json(), {"status": "waiting"})
        ch = begin("phone", m.code).json()["challenge"]
        self.assertEqual(finish("phone", ch).status_code, 200); self.assertEqual(finish("phone", ch).status_code, 403)
        self.assertEqual(m.collect().json()["status"], "approved")
        c.post("/console/pair/deny", data={"csrf": t, "id": ids["tablet"]})
        self.assertEqual(n.collect().json(), {"status": "denied"})
        audit = c.get("/console/audit").text
        self.assertIn("phone was approved to join", audit); self.assertIn("tablet was denied", audit)


class Agents(unittest.TestCase):
    """Wiring, with stand-ins for the agents' own commands that record what they were given."""
    C = {"url": "https://box.example.ts.net", "machine": "lap", "device_machine": "lap", "token": "hvm_f_" + "s" * 43}

    def setUp(self):
        self.home = Path(tempfile.mkdtemp(dir=TMP)); self.bin = self.home / "bin"; self.bin.mkdir()
        for n in ("hermes", "claude", "codex"):
            (self.bin / n).write_text(f'#!/bin/sh\nprintf "%s\\n" "{n} $*" >> {self.home}/calls\n'); (self.bin / n).chmod(0o755)
        e = {"PATH": f"{self.bin}:/usr/bin:/bin", "HERMES_HOME": str(self.home / "h"), "PI_CODING_AGENT_DIR": str(self.home / "o"),
             "HAIVEMIND_KEY_DIR": str(self.home / "hv/keys")}
        p = patch.dict(os.environ, e); p.start(); self.addCleanup(p.stop)

    def test_wire(self):
        (self.home / "h").mkdir(); (self.home / "h/.env").write_text("A=1\nHAIVEMIND_API_TOKEN=old\nB=2\n")
        (self.home / "o").mkdir(); (self.home / "o/mcp.json").write_text('{"mcpServers": {"x": {"url": "y"}}, "z": 1}')
        said = [join.wire(a, self.C) for a in ("hermes", "claude", "omp", "codex")]
        calls = (self.home / "calls").read_text()
        self.assertNotIn(self.C["token"], calls + " ".join(said))  # never on a command line or a screen
        self.assertIn("hermes config set memory.haivemind.device_machine lap", calls); self.assertIn("credential", calls)
        self.assertEqual((self.home / "h/.env").read_text(), f"A=1\nB=2\nHAIVEMIND_API_TOKEN={self.C['token']}\n")
        self.assertEqual(stat.S_IMODE((self.home / "h/.env").stat().st_mode), 0o600)
        d = json.loads((self.home / "o/mcp.json").read_text())
        self.assertEqual((d["z"], set(d["mcpServers"])), (1, {"x", "haivemind"}))
        (self.home / "o/mcp.json").write_text("[]")
        with self.assertRaises(join.JoinError):
            join.wire("omp", self.C)
        self.assertEqual((self.home / "o/mcp.json").read_text(), "[]")

    def test_credential_goes_to_a_pipe_not_a_screen(self):
        join.write_private(join.client_file(), json.dumps(self.C))
        e = dict(os.environ) | {"PYTHONPATH": str(HERE)}
        r = subprocess.run(cmd("credential"), env=e, cwd=HERE, capture_output=True, text=True)
        self.assertEqual(json.loads(r.stdout), {"Authorization": "Bearer " + self.C["token"]})
        out, rc = at_terminal(cmd("credential", "--token"), e)
        self.assertNotEqual(rc, 0); self.assertNotIn(self.C["token"], out)

    def test_addresses(self):
        self.assertEqual(join.base_url("box.example.ts.net/mcp"), "https://box.example.ts.net")
        self.assertEqual(join.base_url("http://127.0.0.1:8900/"), "http://127.0.0.1:8900")
        for bad in ("http://box.example.ts.net", "ftp://x", "https://u:p@x", "https://"):
            with self.assertRaises(join.JoinError):
                join.base_url(bad)


def tearDownModule():
    shutil.rmtree(TMP, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
