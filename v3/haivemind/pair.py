"""Pairing, the server side: a new machine asks to join, the owner approves once, the machine collects its token.

POST /pair/request and /pair/collect are the only routes here that need no token, so both are signed by the
machine's own Ed25519 key, rate limited, and can do nothing until a person approves (cli.py or a console passkey).
The key and token are created together, when the approved machine collects. No plaintext token is ever stored:
if the answer is lost on the way, collecting again replaces the token, until its first use closes the request.
"""
import base64, contextlib, json, re, secrets, time

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from starlette.responses import JSONResponse

from . import sign
from .rooms import h
from .server import failed, over, peer, source

MINUTES = 10           # to approve a code, and again to collect after the approval
ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"  # no 0/O, 1/I/L, U
MAX_WAITING = 20       # machines waiting at once; MAX_PER_ADDR of them from one address
MAX_PER_ADDR = 5
ASK_LIMIT, ASK_GLOBAL = 5, 30          # requests a minute: one address, everyone
COLLECT_LIMIT, COLLECT_GLOBAL = 60, 600
WRONG_CODES = 10       # in MINUTES, terminal and console together; then approving is closed until they age out
MAX_BODY = 4096
MACHINE_RX = r"[A-Za-z0-9][\w.-]{0,63}"
SCHEMA = """
create table if not exists pairing(id integer primary key autoincrement, rid_hash text unique not null, code_hash text unique not null,
  machine text not null, pubkey text not null, src text not null, addr text not null, created real not null, expires real not null,
  status text not null, approved_by text, token_hash text);
"""  # status: waiting -> approved -> done, or denied. Past `expires` it is dead whatever the status says.
asks, collects = {}, {}


def setup(store):
    store.db.executescript(SCHEMA)


@contextlib.contextmanager
def txn(db):
    """All or nothing, also against the CLI, which is another process on the same file."""
    db.execute("begin immediate")
    try:
        yield
    except BaseException:
        db.execute("rollback")
        raise
    db.execute("commit")


# ---------- signed messages ----------
def verify(pubkey, sig, action, /, **fields):
    try:
        Ed25519PublicKey.from_public_bytes(base64.b64decode(pubkey)).verify(
            base64.b64decode(sig, validate=True), sign.pair_payload(action, **fields))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


def blocked(store, machine, pubkey):
    """Why this name cannot be given to this key, or None. Pairing never replaces an existing machine."""
    if store.db.execute("select 1 from tokens where machine=?", (machine,)).fetchone():
        return f"{machine} already has a token. If it is the same machine, run haivemind token revoke {machine} first; if not, join under another --machine name"
    k = store.db.execute("select pubkey, revoked from device_keys where machine=?", (machine,)).fetchone()
    if k and k["revoked"]:  # perhaps because it leaked: pairing must not bring it back
        return f"{machine}'s signing key was revoked. Join under another --machine name"
    if k and k["pubkey"] != pubkey:  # a new key under an old name would make that name's signed memories read as bad
        return f"{machine} is on file with a different signing key. Join under another --machine name"
    return None


# ---------- the new machine ----------
def request(store, machine, pubkey, src, addr):
    """-> (request id for the machine, code for the person). Both are stored hashed."""
    now = time.time()
    with txn(store.db):
        store.db.execute("delete from pairing where expires<?", (now - 86400,))
        store.db.execute("delete from pairing where pubkey=? and status='waiting'", (pubkey,))  # asking again replaces the old code
        live = store.db.execute("select addr from pairing where status='waiting' and expires>?", (now,)).fetchall()
        if len(live) >= MAX_WAITING or sum(r["addr"] == addr for r in live) >= MAX_PER_ADDR:
            return None
        rid, code = secrets.token_urlsafe(32), "".join(secrets.choice(ALPHABET) for _ in range(8))
        store.db.execute("insert into pairing(rid_hash,code_hash,machine,pubkey,src,addr,created,expires,status) values(?,?,?,?,?,?,?,?,'waiting')",
                         (h(rid), h(code), machine, pubkey, re.sub(r"[^\x20-\x7e]", "?", src)[:80], addr, now, now + MINUTES * 60))
        store.audit("pair_request", None, None, machine=machine, fingerprint=sign.fingerprint(pubkey))
    return rid, f"{code[:4]}-{code[4:]}"


def collect(store, rid, server, sig):
    """-> None (unknown id or bad signature) or {"status": waiting|denied|expired|used|refused|approved, ...}."""
    with txn(store.db):
        r = store.db.execute("select * from pairing where rid_hash=?", (h(rid),)).fetchone()
        if not r or not verify(r["pubkey"], sig, "collect", id=rid, server=server):
            return None
        if r["status"] == "denied":
            return {"status": "denied"}
        if r["expires"] <= time.time():
            return {"status": "expired"}
        if r["status"] == "waiting":
            return {"status": "waiting"}
        if r["status"] == "done":  # the answer was lost: swap the token, but only while nobody has used it
            if not store.db.execute("delete from tokens where machine=? and token_hash=? and last_used is null", (r["machine"], r["token_hash"])).rowcount:
                return {"status": "used"}
        else:
            why = blocked(store, r["machine"], r["pubkey"])  # something may have taken the name since the approval
            if why:
                return {"status": "refused", "error": why}
            if not store.db.execute("select 1 from device_keys where machine=? and revoked is null", (r["machine"],)).fetchone():
                store.device_key_add(r["machine"], r["pubkey"], r["approved_by"])
        token = store.token_add(r["machine"], r["approved_by"])
        store.db.execute("update pairing set status='done', token_hash=? where id=?", (h(token), r["id"]))
    return {"status": "approved", "machine": r["machine"], "token": token}


# ---------- the owner ----------
def waiting(store):
    return [dict(r) | {"fingerprint": sign.fingerprint(r["pubkey"])} for r in store.db.execute(
        "select id, machine, pubkey, src, created, expires from pairing where status='waiting' and expires>? order by created", (time.time(),))]


def find(store, code, actor):
    """The waiting request this code belongs to. ValueError says why not."""
    now = time.time()
    if store.db.execute("select count(*) from audit where event='pair_code_fail' and ts>?", (now - MINUTES * 60,)).fetchone()[0] >= WRONG_CODES:
        raise ValueError(f"too many wrong codes; wait {MINUTES} minutes")
    r = store.db.execute("select * from pairing where code_hash=?", (h(re.sub(r"[\s-]", "", code).upper()),)).fetchone()
    if not r:
        store.audit("pair_code_fail", None, actor)
        raise ValueError("no machine is waiting with that code")
    if r["status"] != "waiting":
        raise ValueError("that code was already used; run haivemind join again on the new machine for a new one")
    if r["expires"] <= now:
        raise ValueError("that code expired; run haivemind join again on the new machine for a new one")
    return dict(r) | {"fingerprint": sign.fingerprint(r["pubkey"])}


def approve(store, pid, actor):
    now = time.time()
    with txn(store.db):
        r = store.db.execute("select * from pairing where id=? and status='waiting' and expires>?", (pid, now)).fetchone()
        if not r:
            raise ValueError("that request is no longer waiting")
        why = blocked(store, r["machine"], r["pubkey"])
        if why:
            raise ValueError(why)
        store.db.execute("update pairing set status='approved', approved_by=?, expires=? where id=?", (actor, now + MINUTES * 60, pid))
        store.audit("pair_approve", None, actor, machine=r["machine"], fingerprint=sign.fingerprint(r["pubkey"]))
    return r["machine"]


def deny(store, pid, actor):
    with txn(store.db):
        r = store.db.execute("select machine from pairing where id=? and status='waiting'", (pid,)).fetchone()
        if not r:
            raise ValueError("that request is no longer waiting")
        store.db.execute("update pairing set status='denied' where id=?", (pid,))
        store.audit("pair_deny", None, actor, machine=r["machine"])
    return r["machine"]


# ---------- HTTP ----------
def mount(app, store, host_ok):
    setup(store)

    def err(msg, code):
        return JSONResponse({"error": msg}, code, headers={"Cache-Control": "no-store"})

    def route(fn, table, limit, total):
        async def ep(req):
            # JSON only and no Origin: a web page in someone's browser cannot call this. Funnel is the public internet.
            if "tailscale-funnel-request" in req.headers or "origin" in req.headers or not host_ok(req.headers.get("host", "")):
                return err("refused", 403)
            if req.headers.get("content-type", "").split(";")[0].strip() != "application/json":
                return err("send JSON", 415)
            size = req.headers.get("content-length", "")
            if not size.isdigit() or int(size) > MAX_BODY:
                return err("too large", 413)
            if over(table, peer(req.scope), limit, total):
                return err("too many requests; wait a minute", 429)
            try:
                d = json.loads(await req.body())
                d = {k: d[k] for k in fn.fields}
                if not all(isinstance(v, str) and v.isascii() for v in d.values()):
                    raise ValueError
            except (ValueError, KeyError, TypeError, RecursionError):
                return err("bad request", 400)
            if not host_ok(d["server"]):  # signed by the machine: a fake server cannot pass its request on to this one
                return err("that request was signed for another server", 403)
            return fn(req, **d)
        return ep

    def ask(req, machine, pubkey, server, sig):
        try:
            raw = base64.b64decode(pubkey, validate=True)
        except ValueError:
            raw = b""
        if not re.fullmatch(MACHINE_RX, machine, re.ASCII) or len(raw) != 32 or base64.b64encode(raw).decode() != pubkey:
            return err("bad machine name or key", 400)
        if not verify(pubkey, sig, "request", machine=machine, pubkey=pubkey, server=server):
            return err("the signature does not match the key", 403)
        got = request(store, machine, pubkey, source(req.scope), peer(req.scope))
        if not got:
            return err("too many machines are waiting; try again later", 429)
        return JSONResponse({"id": got[0], "code": got[1], "expires_in": MINUTES * 60}, headers={"Cache-Control": "no-store"})

    def pick_up(req, id, server, sig):
        got = collect(store, id, server, sig)
        if not got:
            return err("too many failures", 429) if failed(req.scope) else err("unknown request", 404)
        return JSONResponse(got, headers={"Cache-Control": "no-store"})

    ask.fields, pick_up.fields = ("machine", "pubkey", "server", "sig"), ("id", "server", "sig")
    app.add_route("/pair/request", route(ask, asks, ASK_LIMIT, ASK_GLOBAL), methods=["POST"])
    app.add_route("/pair/collect", route(pick_up, collects, COLLECT_LIMIT, COLLECT_GLOBAL), methods=["POST"])
