"""haivemind CLI. Granting, approving and revoking access live here only, never in MCP,
and they refuse to run without a terminal: a person runs them."""
import argparse, datetime, getpass, json, os, platform, re, socket, sqlite3, subprocess, sys, tomllib, urllib.request, warnings
from pathlib import Path

from . import __version__

warnings.filterwarnings("ignore", module="pydantic_settings")  # noise from a dependency of mcp, every command
os.umask(0o077)  # every file HaiveMind writes is owner-only

DATA_HOME = Path(os.environ.get("XDG_DATA_HOME") or "~/.local/share").expanduser()
CONFIG = '''# HaiveMind config. No secrets here: tokens are stored hashed in fleet.db.
listen = "127.0.0.1:8900"    # keep loopback; put TLS (Tailscale Serve, a reverse proxy) in front for other machines
allowed_hosts = []           # extra Host headers to accept, e.g. ["host.docker.internal:8900"]
vectors = true               # hybrid search when installed with the [vectors] extra
# vault_dir = "~/.haivemind/vault"
# owner = "Your name"        # shown in the console header
# console_remote = false     # owner console at /console answers loopback only; true also allows other clients
# console_tailscale_auto = false  # true: those Tailscale logins are signed in with no code (so can any program on this host, through Serve
# console_tailscale_socket = "~/.local/share/haivemind/tailscale.sock"  # Serve reaches the console here (tailscale serve --bg unix:PATH); needed for auto sign-in
# console_origins = ["https://your-host.ts.net"]  # the addresses the console is opened at; needed for passkeys and for forms behind Serve
# pairing = true             # false: refuse `haivemind join` requests from new machines
# console_tailscale_users = ["you@example.com"]  # also allow these logins through Tailscale Serve (never Funnel)

[rooms]                      # a second process: haivemind serve --rooms. It never opens the fleet store.
listen = "0.0.0.0:8910"
data_dir = "{rooms_dir}"
public_url = "http://{host}:8910"   # the URL guests reach, e.g. https://<your-host>:10443
allowed_hosts = []           # e.g. ["<your-host>", "<your-host>:*"]
'''


def home():
    return Path(os.environ.get("HAIVEMIND_HOME") or DATA_HOME / "haivemind").expanduser()


def config():
    c = tomllib.loads(CONFIG.format(rooms_dir=DATA_HOME / "haivemind-rooms", host=socket.gethostname().lower()))
    p = home() / "config.toml"
    try:
        ok = p.exists()
    except PermissionError:  # a sandboxed unit that hides the fleet dir: no config there, not a crash
        ok = False
    if ok:
        f = tomllib.loads(p.read_text())
        c["rooms"] |= f.pop("rooms", {})
        c |= f
    r = c["rooms"]  # env wins, so an existing rooms unit keeps working unchanged
    r["data_dir"] = os.environ.get("HAIVEMIND_ROOMS_DIR") or r["data_dir"]
    r["public_url"] = os.environ.get("HAIVEMIND_ROOMS_URL") or r["public_url"]
    os.environ.setdefault("HAIVEMIND_ROOMS_DIR", str(Path(r["data_dir"]).expanduser()))
    os.environ.setdefault("HAIVEMIND_ROOMS_URL", r["public_url"])
    from urllib.parse import urlsplit
    _parts = urlsplit(r["public_url"])
    _hosts = ["127.0.0.1:*", "localhost:*", r["listen"], *r["allowed_hosts"]]
    for _h in (_parts.netloc.lower(), _parts.hostname):
        if _h and _h not in _hosts:
            _hosts.append(_h)
    # the fleet's room link calls http://<rooms listen>/mcp, so that Host must pass too (e.g. listen = "0.0.0.0:8910")
    os.environ.setdefault("HAIVEMIND_ROOMS_HOSTS", ",".join(_hosts))
    return c


def hostport(listen):
    host, _, port = listen.rpartition(":")
    return host.strip("[]"), int(port)


def person():
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        sys.exit("refused: access changes need a person at a terminal")


def when(ts):
    return datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M") if ts else "-"


def store(c):
    from .fleet import Store
    if not (home() / "fleet.db").exists():
        sys.exit("not initialised: run haivemind init")
    return Store(home(), c.get("vault_dir"), c["vectors"])


def snippet(client, url, token):
    if client == "claude":
        return f'claude mcp add --transport http haivemind {url} --header "Authorization: Bearer {token}"'
    if client == "hermes":
        return f"# add to ~/.hermes/config.yaml\nmcp_servers:\n  haivemind:\n    url: {url}\n    headers:\n      Authorization: Bearer {token}"
    if client == "codex":
        return f"export HAIVEMIND_TOKEN={token}   # keep it in your shell env, like a password\ncodex mcp add haivemind --url {url} --bearer-token-env-var HAIVEMIND_TOKEN"
    return json.dumps({"mcpServers": {"haivemind": {"type": "http", "url": url, "headers": {"Authorization": f"Bearer {token}"}}}}, indent=2)  # json and omp (~/.omp/agent/mcp.json)


def health(listen):
    try:
        return json.loads(urllib.request.urlopen(f"http://{listen}/health", timeout=3).read())
    except OSError:
        return None


def encrypted(path):
    """Best effort: is this path on an encrypted volume? True, False or None (unknown)."""
    try:
        if platform.system() == "Darwin":
            return "FileVault is On" in subprocess.run(["fdesetup", "status"], capture_output=True, text=True).stdout
        src = subprocess.run(["findmnt", "-no", "SOURCE", "-T", str(path)], capture_output=True, text=True).stdout.strip()
        return "crypt" in subprocess.run(["lsblk", "-sno", "TYPE", src], capture_output=True, text=True).stdout if src else None
    except OSError:
        return None


def doctor(c):
    bad = 0

    def say(level, msg):
        nonlocal bad
        bad += level == "FAIL"
        print(f"{level:5} {msg}")
    say("ok", f"haivemind {__version__}, python {platform.python_version()}, sqlite {sqlite3.sqlite_version}")
    try:
        import mcp.server  # noqa: F401
        from importlib.metadata import version
        say("ok", f"mcp {version('mcp')}")
        sqlite3.connect(":memory:").execute("create virtual table t using fts5(x)")
        say("ok", "SQLite FTS5 available")
    except Exception as e:
        say("FAIL", f"dependency check: {e}")
    from .fleet import chromadb
    say("ok", "vectors: chromadb installed, hybrid search" if chromadb else "vectors: not installed, FTS5 search (pip install 'haivemind[vectors]' for hybrid)")
    for name, listen in (("fleet", c["listen"]), ("rooms", c["rooms"]["listen"])):
        host = hostport(listen)[0]
        say("ok" if host in ("127.0.0.1", "::1", "localhost") else "WARN",
            f"{name} listens on {listen}" + ("" if host in ("127.0.0.1", "::1", "localhost") else ": not loopback, plain HTTP; put TLS in front"))
    for name, d in (("fleet data", home()), ("rooms data", Path(c["rooms"]["data_dir"]).expanduser()),
                    ("vault", Path(c.get("vault_dir") or home() / "vault").expanduser())):
        if d.exists():
            mode = d.stat().st_mode & 0o777
            say("ok" if not mode & 0o077 else "FAIL", f"{name} {d} mode {mode:o}" + ("" if not mode & 0o077 else ": run chmod 700"))
            enc = encrypted(d)
            say("ok" if enc else "WARN", f"{name} volume encrypted: " + {True: "yes", False: "no, memories are plaintext on disk",
                                                                          None: "unknown, check it yourself"}[enc])
        else:
            say("ok", f"{name} {d} not created yet")
    if (home() / "fleet.db").exists():
        s = store(c)
        ok, at = s.audit_verify()
        say("ok" if ok else "FAIL", "fleet audit chain " + ("verifies" if ok else f"BROKEN at row {at}"))
        for t in s.tokens():
            if t["machine"].startswith("legacy-"):
                say("WARN", f"token {t['machine']} was imported from 2.x (unknown strength, full access): replace it with haivemind token add, then revoke it")
            if (t["last_used"] or t["created"]) < datetime.datetime.now().timestamp() - 30 * 86400:
                say("WARN", f"token for {t['machine']} unused for 30+ days: haivemind token revoke {t['machine']}")
    return 1 if bad else 0


def main(argv=None, prog="haivemind"):
    p = argparse.ArgumentParser(prog=prog, description="HaiveMind: private memory for your AI agents, plus shared rooms.")
    p.add_argument("--version", action="version", version=__version__)
    sub = p.add_subparsers(dest="cmd", required=True)
    i = sub.add_parser("init", help="create the data dir, config and the first machine token")
    i.add_argument("--machine", default=socket.gethostname().split(".")[0])
    s = sub.add_parser("serve", help="run the fleet server, or the rooms server with --rooms")
    s.add_argument("--rooms", action="store_true"); s.add_argument("--host"); s.add_argument("--port", type=int)
    t = sub.add_parser("token", help="fleet tokens, one per machine").add_subparsers(dest="act", required=True)
    t.add_parser("list")
    for a in ("add", "revoke"):
        t.add_parser(a).add_argument("machine")
    k = sub.add_parser("key", help="device signing keys: this machine's own Ed25519 key, and the fleet's public-key registry")\
        .add_subparsers(dest="act", required=True)
    kg = k.add_parser("generate", help="create THIS machine's own signing key (run on the device itself; the private half never leaves it)")
    kg.add_argument("--machine", default=socket.gethostname().split(".")[0])
    kg.add_argument("--force", action="store_true", help="rotate: replace an existing key for this machine")
    k.add_parser("list")
    kr = k.add_parser("register", help="add a device's public key to the fleet registry (run on the fleet server, by a person)")
    kr.add_argument("machine"); kr.add_argument("pubkey")
    k.add_parser("revoke").add_argument("machine")
    j = sub.add_parser("join", help="run on a NEW machine: pair it with your HaiveMind server")
    j.add_argument("url", nargs="?", help="the server's address, e.g. https://box.example.ts.net (or set HAIVEMIND_URL)")
    j.add_argument("--machine", default=re.sub(r"[^A-Za-z0-9_.-]", "-", socket.gethostname().split(".")[0]))
    j.add_argument("--agent", action="append", choices=["hermes", "claude", "omp", "codex"],
                   help="connect this agent (repeatable); without it, each agent found here is offered")
    ap = sub.add_parser("approve", help="run on the server: let a machine that shows this pairing code join (no code: list who is waiting)")
    ap.add_argument("code", nargs="?")
    sub.add_parser("deny", help="run on the server: turn a waiting machine away").add_argument("code")
    cr = sub.add_parser("credential", help="for agent configs: write this machine's auth header to a pipe")
    cr.add_argument("--token", action="store_true", help="the bare token instead of a JSON header")
    cn = sub.add_parser("connect", help="mint a token for a machine, print its MCP client config, install the agent skill")
    cn.add_argument("client", choices=["claude", "hermes", "omp", "codex", "json"]); cn.add_argument("machine")
    cn.add_argument("--no-skill", action="store_true", help="do not install the HaiveMind skill for this agent")
    cn.add_argument("--force", action="store_true", help="replace a skill file haivemind did not write")
    sub.add_parser("doctor"); sub.add_parser("status"); sub.add_parser("reindex")
    sub.add_parser("export").add_argument("file", nargs="?", default="-")
    sub.add_parser("import").add_argument("file")
    sub.add_parser("export-keys", help="device signing keys (public halves only) for moving to a new data dir")\
        .add_argument("file", nargs="?", default="-")
    sub.add_parser("import-keys").add_argument("file")
    mg = sub.add_parser("migrate", help="one-shot import of a 2.x Chroma store (a cold copy of data/chroma) into a fresh data dir")
    mg.add_argument("--from-chroma", required=True); mg.add_argument("--tokens-from", help="2.x config.json: import its tokens as hashes")
    mg.add_argument("--skip-token", action="append", default=[], help="2.x token name not to import (repeatable)")
    mg.add_argument("--demote-prefix", help="after verify, move live records whose content starts with this (e.g. '[OBS-MEM]') into category security")
    r = sub.add_parser("room").add_subparsers(dest="act", required=True)
    c = r.add_parser("create"); c.add_argument("name"); c.add_argument("--owner", required=True)
    r.add_parser("list")
    for a in ("members", "archive"):
        r.add_parser(a).add_argument("room")
    for a in ("invite", "approve", "revoke", "renew"):
        x = r.add_parser(a); x.add_argument("room"); x.add_argument("member")
        if a == "invite":
            x.add_argument("--role", default="member", choices=["member", "reader"])
    sh = sub.add_parser("share", help="room items waiting for a person").add_subparsers(dest="act", required=True)
    sh.add_parser("list").add_argument("room", nargs="?")
    for a in ("approve", "reject"):
        sh.add_parser(a).add_argument("pending_id")
    cp = sub.add_parser("console", help="print a one-time login link for the owner web console")
    cp.add_argument("--totp", action="store_true", help="set up sign-in with an authenticator app (replaces any earlier secret)")
    cp.add_argument("--no-totp", action="store_true", help="turn authenticator-app sign-in off")
    au = sub.add_parser("audit").add_subparsers(dest="act", required=True)
    au.add_parser("verify"); t = au.add_parser("tail"); t.add_argument("-n", type=int, default=20); t.add_argument("--rooms", action="store_true")
    a = p.parse_args(argv)
    cfg = config()
    rooms_dir = Path(cfg["rooms"]["data_dir"]).expanduser()
    fleet_url = f"http://{cfg['listen']}/mcp"

    if a.cmd == "credential":
        from . import join
        if sys.stdout.isatty():
            sys.exit("refused: this would show the token on screen; it is meant for an agent's config")
        c = join.client() or sys.exit("this machine has not joined: run haivemind join")
        return print(c["token"] if a.token else json.dumps({"Authorization": f"Bearer {c['token']}"}))
    if a.cmd == "join":
        from . import join
        tty = sys.stdin.isatty() and sys.stdout.isatty()
        url = a.url or os.environ.get("HAIVEMIND_URL") or (tty and input("HaiveMind server address: ").strip())
        if not url:
            sys.exit("which server? haivemind join https://your-server")
        try:
            return join.join(url, a.machine, a.agent, (lambda s: input(s).strip().lower() in ("", "y", "yes")) if tty else None,
                             lambda s: print(s, flush=True))
        except join.JoinError as e:
            sys.exit(f"not joined: {e}")
        except (KeyboardInterrupt, EOFError):
            sys.exit("\nstopped")
    if a.cmd == "init":
        from .fleet import Store
        h, new = home(), not (home() / "config.toml").exists()
        S = Store(h, cfg.get("vault_dir"), False)
        if new:
            (h / "config.toml").touch(mode=0o600)
            (h / "config.toml").write_text(CONFIG.format(rooms_dir=rooms_dir, host=socket.gethostname().lower()))
        print(f"data dir {h} (mode 700)\nconfig   {h / 'config.toml'}")
        if S.tokens():
            return print("already initialised. New machine: run haivemind join <this server's https address> on it")
        token = S.token_add(a.machine)
        print(f"\nToken for {a.machine}, shown once. Store it like a password:\n{token}\n")
        print(f"Start the server: haivemind serve\nThen add it to your agent (Claude Code):\n{snippet('claude', fleet_url, token)}")
        return print(f"\nOther clients: haivemind connect <hermes|omp|codex|json> <machine> mints a token per machine.")
    if a.cmd == "serve":
        if a.rooms:
            from . import server
            host, port = hostport(cfg["rooms"]["listen"])
            return server.serve(a.host or host, a.port or port)
        from .fleet import RoomLink, serve
        host, port = hostport(cfg["listen"])
        hosts = ["127.0.0.1:*", "localhost:*", *cfg["allowed_hosts"]]
        return serve(store(cfg), RoomLink(rooms_dir, f"http://{cfg['rooms']['listen']}"), a.host or host, a.port or port, hosts,
                     cfg.get("console_remote", False), tuple(cfg.get("console_tailscale_users", [])), cfg.get("owner", "Owner"),
                     cfg.get("console_tailscale_auto", False), cfg.get("console_tailscale_socket", ""), tuple(cfg.get("console_origins", [])),
                     cfg.get("pairing", True))
    if a.cmd == "doctor":
        return doctor(cfg)

    from .rooms import Denied, Rooms
    try:
        if a.cmd == "token":
            S = store(cfg)
            if a.act == "list":
                for x in S.tokens():
                    print(f"{x['machine']:20} created {when(x['created'])}  last used {when(x['last_used'])} {x['last_src'] or ''}")
            elif a.act == "add":
                person(); print(f"Token for {a.machine}, shown once:\n{S.token_add(a.machine)}")
            else:
                person(); print(f"revoked {S.token_revoke(a.machine)} token(s) for {a.machine}")
        elif a.cmd == "key":
            from . import sign
            if a.act == "generate":
                try:
                    path, pub = sign.generate_device_key(a.machine, force=a.force)
                except FileExistsError as e:
                    sys.exit(f"{e}")
                print(f"Signing key for {a.machine} saved to {path} (0600; never copy this file off the device).")
                print(f"Public key:  {pub}")
                print(f"Fingerprint: {sign.fingerprint(pub)}")
                print(f"\nRegister it on the fleet server:\n  haivemind key register {a.machine} {pub}")
            elif a.act == "list":
                for x in store(cfg).device_keys():
                    status = f"revoked {when(x['revoked'])}" if x["revoked"] else "active"
                    print(f"{x['machine']:20} {sign.fingerprint(x['pubkey']):18} added {when(x['added'])} by {x['added_by'] or '?'}  {status}")
            elif a.act == "register":
                person()
                try:
                    store(cfg).device_key_add(a.machine, a.pubkey, actor="person")
                except ValueError as e:
                    sys.exit(f"{e}")
                print(f"registered {a.machine}'s signing key (fingerprint {sign.fingerprint(a.pubkey)})")
            else:
                person(); print(f"revoked {store(cfg).device_key_revoke(a.machine, actor='person')} key(s) for {a.machine}")
        elif a.cmd in ("approve", "deny"):
            from . import pair
            S = store(cfg)
            pair.setup(S)
            if not a.code:
                for x in pair.waiting(S):
                    print(f"{x['machine']:20} key {x['fingerprint']}  from {x['src']}  asked {when(x['created'])}")
                return print("To let one in: haivemind approve <the code it shows>")
            person()
            x = pair.find(S, a.code, "person")
            if a.cmd == "deny":
                return print(f"denied {pair.deny(S, x['id'], 'person')}")
            print(f"Machine:          {x['machine']}\nKey fingerprint:  {x['fingerprint']}\nAsked from:       {x['src']}, {when(x['created'])}")
            print("Check that the name and the fingerprint match what that machine shows. It gets full access to your memories.")
            if input("Approve? [y/N] ").strip().lower() not in ("y", "yes"):
                return print(f"not approved; still waiting. To turn it away: {prog} deny {a.code}")
            print(f"{pair.approve(S, x['id'], 'person')} approved. It finishes by itself within a few seconds.")
        elif a.cmd == "connect":
            person()
            if not a.no_skill:  # before the token, so a refusal leaves no orphan token behind
                from . import skills
                if a.client == "json":
                    print(f"agent rules: paste {skills.BODY} into your agent's AGENTS.md or system prompt", file=sys.stderr)
                else:
                    try:
                        print("skill %s: %s" % skills.install(a.client, a.force)[::-1], file=sys.stderr)
                    except FileExistsError as e:
                        sys.exit(f"refused: {e} Or --no-skill.")
            print(snippet(a.client, fleet_url, store(cfg).token_add(a.machine)))
        elif a.cmd == "status":
            for name, listen in (("fleet", cfg["listen"]), ("rooms", cfg["rooms"]["listen"])):
                print(f"{name:6} {listen:22} {'up' if health(listen) else 'down'}")
            if (home() / "fleet.db").exists():
                st = store(cfg).stats()
                print(f"memories {st['total_memories']} in {len(st['categories'])} categories, {st['deleted']} deleted, "
                      f"search {st['search']}, machines: {', '.join(st['machines']) or '-'}")
            if (rooms_dir / "rooms.db").exists():
                R = Rooms(rooms_dir)
                for x in R.db.execute("select name from rooms where archived is null"):
                    act = sum(m["status"] == "active" for m in R.members(x["name"]))
                    print(f"room {x['name']}: {act} active members, {len(R.pending_list(x['name']))} waiting for a person")
        elif a.cmd == "reindex":
            print(f"reindexed {store(cfg).reindex()} memories")
        elif a.cmd == "export":
            out = sys.stdout if a.file == "-" else open(a.file, "x", opener=lambda f, fl: os.open(f, fl, 0o600))
            n = store(cfg).export(out)
            print(f"exported {n} memories (plaintext: encrypt it, e.g. with age or gpg)", file=sys.stderr)
        elif a.cmd == "import":
            with open(a.file) as f:
                print(f"imported {store(cfg).import_(f)} memories")
        elif a.cmd == "export-keys":
            out = sys.stdout if a.file == "-" else open(a.file, "x", opener=lambda f, fl: os.open(f, fl, 0o600))
            n = store(cfg).export_device_keys(out)
            print(f"exported {n} device public keys (no private key material; still worth keeping access to this restricted)", file=sys.stderr)
        elif a.cmd == "import-keys":
            with open(a.file) as f:
                print(f"imported {store(cfg).import_device_keys(f)} device public keys")
        elif a.cmd == "migrate":
            if a.tokens_from:
                person()  # importing tokens grants access
            from . import migrate
            from .fleet import Store
            S = Store(home(), cfg.get("vault_dir"), cfg["vectors"])
            counts, secs = migrate.migrate(S, a.from_chroma)
            print(f"migrated {sum(c['source'] for c in counts.values())} records in {secs:.0f}s")
            if a.tokens_from:
                print("tokens imported for:", ", ".join(migrate.import_tokens(S, a.tokens_from, a.skip_token)))
                print("note: 2.x scopes are not carried over. Every imported token has full access. Replace each one, then revoke it.")
            if migrate.verify(S, a.from_chroma):
                return 1
            if a.demote_prefix:
                print(f"demoted {migrate.demote(S, a.demote_prefix)} records starting with {a.demote_prefix!r} into security")
            return 0
        elif a.cmd == "console":
            from .console import LOGIN_MINUTES, login_code, totp_off, totp_setup
            person()
            if a.totp:
                secret, uri = totp_setup(store(cfg), cfg.get("owner", "owner"))
                print("Add this to an authenticator app (type the key in, or make a QR code from the link). It is shown once.")
                print(f"key:  {secret}\nlink: {uri}\nThen sign in at http://{cfg['listen']}/console/login with the 6-digit code.")
                return 0
            if a.no_totp:
                print("authenticator sign-in turned off" if totp_off(store(cfg)) else "authenticator sign-in was not set up")
                return 0
            print(f"Owner console, works once within {LOGIN_MINUTES} minutes:\nhttp://{cfg['listen']}/console/login/{login_code(store(cfg))}")
        elif a.cmd == "room":
            R, url = Rooms(rooms_dir), cfg["rooms"]["public_url"].rstrip("/")
            if a.act == "create":
                existing = R.db.execute("select * from rooms where name=?", (a.name,)).fetchone()
                p = R.create_room(a.name, a.owner)
                if existing:
                    print(f"room {a.name} already exists, owner {existing['owner']}. Owner token file: {p}")
                else:
                    print(f"room {a.name} created, owner {a.owner}. Owner token file: {p}")
                    print(f"Share policy: {R.dir / 'policy' / (a.name + '.toml')}\nServe it: haivemind serve --rooms")
            elif a.act == "list":
                for x in R.db.execute("select * from rooms"):
                    print(x["name"], "owner", x["owner"], "archived" if x["archived"] else "")
            elif a.act == "members":
                for m in R.members(a.room):
                    print(f"{m['name']:16} {m['role']:7} {m['status']:8} expires {when(m['expires'])}  last used {when(m['last_used'])} {m['last_src'] or ''}")
            elif a.act == "invite":
                person(); code = R.invite(a.room, a.member, a.role)
                print(f"One-time link for {a.member}, valid 24h. Send it over a channel you already trust:\n{url}/join/{code}")
                print(f"When they accept, they see a six-digit code. Get it from them, then: {prog} room approve {a.room} {a.member}")
            elif a.act == "approve":
                person(); R.approve(a.room, a.member, getpass.getpass(f"Code {a.member} reads to you: "))
                print(f"{a.member} is active in {a.room}")
            elif a.act == "revoke":
                person(); print(f"revoked {R.revoke(a.room, a.member)} seat(s)")
            elif a.act == "renew":
                person(); print(f"renewed {R.renew(a.room, a.member)} seat(s) for 90 days")
            elif a.act == "archive":
                person(); R.db.execute("update rooms set archived=strftime('%s','now') where name=?", (a.room,))
                (R.dir / "owner-tokens" / f"{a.room}.token").unlink(missing_ok=True)  # dead token: else every fleet inbox fails auth, then 429
                R.audit("archive", a.room, "person"); print(f"{a.room} archived; every token for it is dead")
        elif a.cmd == "share":
            R = Rooms(rooms_dir)
            if a.act == "list":
                for x in R.pending_list(a.room):
                    print(f"\n{x['id']}  {x['room']}  {x['kind']} by {x['by_member']}  {when(x['created'])}  why: {', '.join(x['reasons'])}")
                    print(json.dumps(x["payload"], indent=2)[:4000])
            else:
                person(); print(R.pending_decide(a.pending_id, a.act == "approve") or "rejected")
        elif a.cmd == "audit":
            chains = [("fleet", store(cfg))] if (home() / "fleet.db").exists() else []
            chains += [("rooms", Rooms(rooms_dir))] if (rooms_dir / "rooms.db").exists() else []
            if a.act == "verify":
                bad = 0
                for name, x in chains:
                    ok, at = x.audit_verify(); bad += not ok
                    print(f"{name} audit chain ok, head {at}" if ok else f"{name} audit chain BROKEN at row {at}")
                return 1 if bad else 0
            for name, x in chains:
                if (name == "rooms") == a.rooms:
                    for e in list(x.db.execute("select * from audit order by seq desc limit ?", (a.n,)))[::-1]:
                        print(when(e["ts"]), e["room"] or "-", e["actor"] or "-", e["event"], e["detail"])
    except (Denied, ValueError) as e:
        sys.exit(f"refused: {e}")


def rooms_main(argv=None):
    """The old haivemind-rooms entry point: same commands, but `serve` means the rooms server."""
    argv = list(sys.argv[1:] if argv is None else argv)
    return main(argv[:1] + ["--rooms"] + argv[1:] if argv[:1] == ["serve"] else argv, prog="haivemind-rooms")


if __name__ == "__main__":  # `python -m haivemind.cli` is what the deployed rooms unit runs: keep its meaning
    sys.exit(rooms_main())
