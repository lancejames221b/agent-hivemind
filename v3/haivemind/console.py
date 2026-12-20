"""HaiveMind owner console: server-rendered pages under /console on the fleet process. No script, no framework.

Rooms run in their own process; the console opens the rooms data dir directly, the same way the CLI does.
Login is a one-time link from `haivemind console` (another process), so codes and sessions live in fleet.db, hashed.
Every page escapes every value: memory and room content is written by agents and other people.
"""
import base64, contextlib, sys, datetime, hashlib, hmac, html, json, os, re, secrets, socket, time, urllib.parse

from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import __version__, pair, passkey
from . import sign as devsign
from .passkey import PasskeyError
from .rooms import Denied, Rooms, h
from .server import SERVE_PEER, failed

ACTOR = "console"
_console_key = []  # lazy singleton cache: [] = not checked yet, [None] = checked, no key on file, [key] = loaded


def _console_signing_key():
    """The console runs on the same machine as the fleet server, so -- unlike a remote MCP client --
    it's fine for it to hold its own local device key the same way a CLI script would. Until a key
    for machine "console" exists at devsign.DEFAULT_KEY_DIR (none is generated automatically: there
    is no CLI surface for that yet), edits made here just stay unsigned, same as before this feature."""
    if not _console_key:
        try:
            _console_key.append(devsign.load_device_private_key(ACTOR))
        except FileNotFoundError:
            _console_key.append(None)
    return _console_key[0]
COOKIE = "hvm_console"
THEME = "hvm_theme"  # light | dark; absent = follow the system
SESSION_HOURS = 12
LOGIN_MINUTES = 5
TOTP_STEP = 30
TOTP_LOCK_AFTER = 5     # wrong codes in a row, from any address
TOTP_LOCK_MINUTES = 10  # then the code form is closed this long; the terminal link still works
PAGE = 25
MAX_FORM = 2 << 20
SCHEMA = """
create table if not exists console_login(code_hash text primary key, expires real not null, used real);
create table if not exists console_totp(id integer primary key check(id=1), secret text not null, last_step integer not null default 0,
                                        fails integer not null default 0, locked real not null default 0);
create table if not exists console_recovery(code_hash text primary key, used real);
create table if not exists console_passkey(cred_id text primary key, x text not null, y text not null, count integer not null default 0,
                                           name text not null, created real not null, used real);
create table if not exists console_challenge(challenge text primary key, kind text not null, expires real not null);
create table if not exists console_session(sid_hash text primary key, csrf text not null, expires real not null);
"""
HDRS = {"Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'; form-action 'self'; base-uri 'none'",
        "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "Cache-Control": "no-store",
        "X-Frame-Options": "DENY"}
NAV = (("Home", ""), ("Memories", "/memories"), ("Rooms", "/rooms"), ("Audit", "/audit"), ("Settings", "/settings"), ("Help", "/help"))
e = html.escape
LOGO = ('<svg class="logo" viewBox="0 0 32 32" aria-hidden="true"><path class="hx" d="M16 2 28.1 9v14L16 30 3.9 23V9z"/>'
        '<path class="hi" d="M16 9.5 21.6 12.75v6.5L16 22.5l-5.6-3.25v-6.5z"/><circle class="hc" cx="16" cy="16" r="2.2"/></svg>')
FAVICON = ('<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32"><path fill="#C98A12" d="M16 2 28.1 9v14L16 30 3.9 23V9z"/>'
           '<path fill="none" stroke="#fff" stroke-width="2" d="M16 9.5 21.6 12.75v6.5L16 22.5l-5.6-3.25v-6.5z"/>'
           '<circle fill="#fff" cx="16" cy="16" r="2.2"/></svg>')


TYPES = {"url": "a web link", "email": "an email address", "file_path": "a file path", "internal_address": "an internal network address",
         "code": "code", "secret": "something that looks like a secret", "text": "plain text"}


def why(reason, who, pol):
    """One held-share reason in words. Rule names come from rooms.Rooms.verdict."""
    rule, _, arg = reason.partition(":")
    return {"taint": f"{who} wrote it within {pol.get('taint_minutes', 30)} minutes of reading content another member put in this room, "
                     "so it may repeat what they wrote. Check it before it is shared.",
            "cap": f"{who} already shared {pol.get('max_auto_per_hour', 20)} things in the last hour, the most this room shares automatically.",
            "outside_source": f"It came from outside your own fleet ({arg}).",
            "category": f"This room asks you first before sharing anything in the {arg} category.",
            "type": f"It contains {TYPES.get(arg, arg)}, and this room asks you first for that.",
            "secret": f"It looks like it contains a secret ({arg}).",
            "tag": f"It is tagged {arg}, which this room never shares.",
            "too_large": "It is larger than this room allows."}.get(rule, reason)


def held_summary(p):
    """(headline, the text that would be shared) for a pending share."""
    x, who = p["payload"], p["by_member"]
    if p["kind"] == "handoff":
        body = "\n\n".join(f"{k.replace('_', ' ').capitalize()}:\n{v if isinstance(v, str) else json.dumps(v, ensure_ascii=False)}"
                            for k, v in x.get("fields", {}).items() if v)
        return f"{who} wants to hand off \u201c{x.get('title', '')}\u201d to {x.get('to', '')}", body
    if p["kind"] == "update":
        return f"{who} wants to change memory {x.get('memory_id', '')}", x.get("content") or ""
    tags = ", ".join(x.get("tags") or [])
    return f"{who} wants to share a {x.get('category', 'global')} memory" + (f" (tags: {tags})" if tags else ""), x.get("content", "")


def scheme(req):
    return "https" if getattr(req.state, "tailnet", False) else req.url.scheme  # Serve terminates TLS, then speaks http to us


def theme_of(req):
    t = req.cookies.get(THEME)
    return t if t in ("light", "dark") else None


def q(s):
    return urllib.parse.quote(str(s), safe="")


def login_code(store):
    """`haivemind console` calls this: a single-use code, valid LOGIN_MINUTES, stored hashed."""
    store.db.executescript(SCHEMA)
    code = secrets.token_urlsafe(24)
    store.db.execute("insert into console_login values(?,?,null)", (h(code), time.time() + LOGIN_MINUTES * 60))
    store.audit("console_link", None, "person")
    return code


def totp_at(secret: str, step: int) -> str:
    """RFC 6238 (SHA-1, 6 digits, 30 s), the format every authenticator app reads."""
    mac = hmac.new(base64.b32decode(secret), step.to_bytes(8, "big"), hashlib.sha1).digest()
    o = mac[-1] & 15
    return f"{(int.from_bytes(mac[o:o + 4], 'big') & 0x7fffffff) % 1000000:06d}"


def totp_new() -> str:
    return base64.b32encode(secrets.token_bytes(20)).decode()  # 20 bytes -> 32 characters, no padding


def totp_uri(secret, name="owner"):
    return f"otpauth://totp/HaiveMind:{urllib.parse.quote(name)}?secret={secret}&issuer=HaiveMind"


def totp_valid_secret(secret: str) -> bool:
    return bool(re.fullmatch(r"[A-Z2-7]{32}", secret))


def totp_enable(store, secret, used_step=0):
    store.db.executescript(SCHEMA)
    store.db.execute("insert or replace into console_totp values(1,?,?,0,0)", (secret, used_step))
    store.audit("console_totp_set", None, "person")


def recovery_codes(store, n=8):
    """New single-use recovery codes replace the old ones. Stored hashed; the plain codes are returned once."""
    store.db.executescript(SCHEMA)
    out = []
    store.db.execute("delete from console_recovery")
    for _ in range(n):
        raw = base64.b32encode(secrets.token_bytes(8)).decode().lower()[:12]
        code = "-".join(raw[i:i + 4] for i in range(0, 12, 4))
        store.db.execute("insert into console_recovery values(?,null)", (h(code.replace("-", "")),))
        out.append(code)
    store.audit("console_recovery_new", None, "person")
    return out


def totp_setup(store, name="owner"):
    """`haivemind console --totp` (a person at a terminal) calls this: a new secret replaces any old one.
    Returns (secret, otpauth uri). The secret is shown once, here; the console never displays it."""
    store.db.executescript(SCHEMA)
    secret = totp_new()
    totp_enable(store, secret)
    return secret, totp_uri(secret, name)


def totp_off(store):
    store.db.executescript(SCHEMA)
    n = store.db.execute("delete from console_totp").rowcount
    store.db.execute("delete from console_recovery")
    if n:
        store.audit("console_totp_off", None, "person")
    return bool(n)


def totp_check(store, code: str) -> str:
    """'ok' | 'bad' | 'locked' | 'off'. A code works once (its time step is remembered), the previous and next
    step are accepted for clock drift, and TOTP_LOCK_AFTER wrong codes in a row close the form for TOTP_LOCK_MINUTES."""
    row = store.db.execute("select secret, last_step, fails, locked from console_totp").fetchone()
    if not row:
        return "off"
    now = time.time()
    if row["locked"] > now:
        return "locked"
    step = int(now // TOTP_STEP)
    code = code.strip().replace(" ", "")
    hit = None
    if not code.isdigit():  # a recovery code: single use, same lockout as a wrong code
        plain = code.lower().replace("-", "")
        if len(plain) == 12 and store.db.execute("update console_recovery set used=? where code_hash=? and used is null",
                                                  (now, h(plain))).rowcount == 1:
            store.db.execute("update console_totp set fails=0")
            return "ok"
    for st in (step - 1, step, step + 1):
        if st > row["last_step"] and code.isdigit() and hmac.compare_digest(totp_at(row["secret"], st), code):
            hit = st
    if hit is not None:
        # compare-and-set: two racing requests with the same code cannot both pass
        if store.db.execute("update console_totp set last_step=?, fails=0 where last_step<?", (hit, hit)).rowcount == 1:
            return "ok"
    fails = row["fails"] + 1
    lock = now + TOTP_LOCK_MINUTES * 60 if fails >= TOTP_LOCK_AFTER else 0
    store.db.execute("update console_totp set fails=?, locked=?", (0 if lock else fails, lock))
    return "bad"


def when(ts):
    if isinstance(ts, str):
        ts = datetime.datetime.fromisoformat(ts).timestamp()
    return time.strftime("%Y-%m-%d %H:%M", time.localtime(ts)) if ts else "-"


def snip(s, n=160):
    s = " ".join(s.split())
    return s if len(s) <= n else s[:n] + "…"


ACTORS = {"person": "You, at a terminal", "console": "You, in this console"}


def who_is(actor):
    if not actor:
        return "Someone without a valid token"
    if actor in ACTORS:
        return ACTORS[actor]
    if actor.startswith("legacy-"):
        return f"{actor[7:]} (token carried over from 2.x)"
    return actor


def sentence(ev, room, d, actor=None):
    """One audit event as a sentence. Ids and counts only: the audit log never holds content."""
    n, w = (lambda k: d.get(k)), (f" in {room}" if room else "")
    m = n("member")
    return {"auth_fail": "A request with a bad or missing token was refused.",
            "console_link": "A one-time console login link was made.",
            "console_login": "Signed in to the console.",
            "console_login_fail": "A console login link or sign-in code that was not valid was tried.",
            "console_totp_set": "Authenticator-app sign-in was set up for the console.",
            "console_totp_off": "Authenticator-app sign-in was turned off for the console.",
            "console_recovery_new": "New sign-in recovery codes were made.",
            "console_passkey_add": "A passkey was added for the console.",
            "console_passkey_remove": "A passkey was removed from the console.",
            "pair_request": f"{n('machine')} asked to join (key {n('fingerprint')}).",
            "pair_approve": f"{n('machine')} was approved to join (key {n('fingerprint')}).",
            "pair_deny": f"{n('machine')} was denied.", "pair_code_fail": "A pairing code that no machine is waiting with was tried.",
            "device_key_add": f"A signing key was added for {n('machine')}.",
            "device_key_revoke": f"The signing key for {n('machine')} was revoked.",
            "token_add": f"A machine token was added for {n('machine')}" + (" (carried over from 2.x)." if n("imported") else "."),
            "token_revoke": f"The token for {n('machine')} was revoked.",
            "write": f"A memory was saved{w}.", "update": f"A memory was changed{w}.",
            "delete": f"A memory was deleted{w}.", "hard_delete": f"A memory was erased for good{w}.",
            "import": f"{n('rows')} memories were imported.",
            "vault_push": f"A file was saved to the vault ({n('file')}).",
            "share": f"{n('stored')} of {n('items')} memories were shared{w}.",
            "handoff": f"A handoff was sent{w}.", "handoff_status": f"A handoff{w} was marked {n('status')}.",
            "migrate": f"{n('records')} records were migrated from a 2.x store.",
            "demote": f"{n('records')} memories were moved to {n('to')}.",
            "room_create": f"The room {room} was created.", "archive": f"The room {room} was archived. Every token for it stopped working.",
            "invite": f"{m} was invited{w} as a {n('role')}.", "redeem": f"{who_is(actor) if actor else 'Someone'} opened an invite{w}.",
            "redeem_fail": "An invite link that was not valid was tried.", "approve": f"{m} was approved{w}.",
            "approve_fail": f"A wrong check code was entered for {m}{w}.",
            "revoke": f"{m} was removed{w}.", "renew": f"{m}'s access{w} was renewed.",
            "pending_approve": f"A held share{w} was approved.", "pending_reject": f"A held share{w} was rejected.",
            "refused": f"A share{w} was refused by the room's rules.", "pending": f"A share{w} was held for your approval.",
            "read": f"Room content was read{w}."}.get(ev, ev.replace("_", " ").capitalize() + ".")


def raw_detail(d):
    """Nothing when the event carries no detail; otherwise the raw JSON, folded away."""
    if not d or d.strip() in ("{}", "null"):
        return ""
    try:
        d = json.dumps(json.loads(d), indent=2, ensure_ascii=False)
    except ValueError:
        pass
    return f"<details><summary>Raw</summary><pre>{e(d)}</pre></details>"


def flash(msg, err=False):
    return f'<p class="flash{" err" if err else ""}" role="status">{e(msg)}</p>' if msg else ""


def form(s, action, inner, cls=""):
    return (f'<form method="post" action="{e(action)}" class="{cls}"><input type="hidden" name="csrf" value="{e(s["csrf"])}">'
            f'{inner}</form>')


def hidden(**kw):
    return "".join(f'<input type="hidden" name="{k}" value="{e(str(v))}">' for k, v in kw.items())


POLICY_WORDS = {"taint_minutes": ("Hold a share written within this many minutes of reading another member's content", "minutes"),
                "max_auto_per_hour": ("Most things one member shares automatically in an hour", ""),
                "never_share_tags": ("Tags that are never shared", ""), "auto_share": ("Share without asking", ""),
                "ask_for_types": ("Ask first when a share contains", ""), "ask_for_categories": ("Ask first for these categories", ""),
                "secret": ("Content that looks like a secret", ""), "default": ("When no rule applies, a share is", ""), "max_bytes": ("Largest share allowed", "bytes")}


def policy_facts(path):
    try:
        import tomllib
        d = tomllib.loads(path.read_text())
    except (OSError, ValueError):
        return ""
    rows = "".join(f"<dt>{e(POLICY_WORDS.get(k, (k.replace('_', ' ').capitalize(), ''))[0])}</dt><dd>{e(str(v) if not isinstance(v, list) else ', '.join(map(str, v)) or 'none')} "
                   f"{e(POLICY_WORDS.get(k, ('', ''))[1])}</dd>" for k, v in d.items() if not isinstance(v, dict))
    return f'<dl class="facts">{rows}</dl>' if rows else ""


def table(heads, rows, empty="Nothing here."):
    if not rows:
        return f'<div class="pad muted">{e(empty)}</div>'
    return (f'<table><thead><tr>{"".join(f"<th>{x}</th>" for x in heads)}</tr></thead><tbody>'
            + "".join(rows) + "</tbody></table>")


def theme_switch(s):
    cur = s.get("theme") or "system"
    btns = "".join(f'<button name="theme" value="{v}" aria-pressed="{str(v == cur).lower()}" title="{t}">{t}</button>'
                   for v, t in (("system", "Auto"), ("light", "Light"), ("dark", "Dark")))
    return form(s, "/console/theme", hidden(back=s.get("path", "/console")) + f'<span class="seg" role="group" aria-label="Theme">{btns}</span>', "inline")


def layout(title, cur, body, s=None, band="", theme=None):
    theme = (s or {}).get("theme") or theme
    nav = "".join(f'<a href="/console{p}"{" aria-current=page" if n == cur else ""}>{n}</a>' for n, p in NAV)
    who = (f'<span class="host" title="You are signed in as the owner of this HaiveMind"><span class="live" aria-hidden="true"></span>'
           f'{e(s["owner"])}</span>') if s and s.get("owner") else ""
    out = (theme_switch(s) + form(s, "/console/logout", '<button class="quiet">Sign out</button>', "inline")) if s else ""
    return f"""<!doctype html><html lang="en"{f' data-theme="{theme}"' if theme else ""}><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><meta name="color-scheme" content="light dark">
<title>{e(title)} · HaiveMind</title><link rel="icon" href="/console/favicon.svg" type="image/svg+xml"><link rel="stylesheet" href="/console/style.css"></head><body>
<header class="bar"><div class="bar-in"><a class="mark" href="/console">{LOGO}<span>H<b>ai</b>veMind</span></a><nav aria-label="Console">{nav}</nav>
{who}{out}</div></header>{band}<main>{body}</main>
<footer><span class="fmark">{LOGO}HaiveMind {e(__version__)}</span><span>Owner only. Room content is written by other people: it is shown, never run.</span></footer>
</body></html>"""


def resp(body, code=200):
    return HTMLResponse(body, code, headers=HDRS)


def confirm(s, action, back, text, button, **fields):
    return (f'<h1>Confirm</h1><section class="card pad needs"><p>{e(text)}</p>'
            + form(s, action, hidden(sure="yes", **fields) + f'<button class="danger">{e(button)}</button> '
                   f'<a class="btn" href="{e(back)}">Cancel</a>') + "</section>")


PASSKEY_JS = r"""
(() => {
const b2u = b => btoa(String.fromCharCode(...new Uint8Array(b))).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const u2b = s => Uint8Array.from(atob(s.replace(/-/g, '+').replace(/_/g, '/')), c => c.charCodeAt(0));
const say = t => { const m = document.getElementById('pk-msg'); if (m) m.textContent = t; };
async function post(url, fields) {
  const r = await fetch(url, {method: 'POST', credentials: 'same-origin', headers: {'Content-Type': 'application/x-www-form-urlencoded'}, body: new URLSearchParams(fields)});
  const j = await r.json().catch(() => ({error: 'The server did not answer properly.'}));
  if (!r.ok) throw new Error(j.error || 'That did not work.');
  return j;
}
async function prove(begin, finish, fields) {
  try {
    say('Waiting for your passkey...');
    const o = await post(begin, fields);
    const c = await navigator.credentials.get({publicKey: {challenge: u2b(o.challenge), rpId: o.rpId, userVerification: 'required', timeout: 60000,
      allowCredentials: o.allow.map(id => ({type: 'public-key', id: u2b(id)}))}});
    const j = await post(finish, {...fields, data: JSON.stringify({id: b2u(c.rawId), clientDataJSON: b2u(c.response.clientDataJSON),
      authenticatorData: b2u(c.response.authenticatorData), signature: b2u(c.response.signature)})});
    location.href = j.to;
  } catch (x) { say(x.message || 'Cancelled.'); }
}
const login = document.querySelector('[data-passkey-login]');
if (login) login.addEventListener('click', () => prove('/console/login/passkey/begin', '/console/login/passkey/finish', {}));
for (const b of document.querySelectorAll('[data-passkey-pair]')) b.addEventListener('click', () => prove('/console/pair/begin', '/console/pair/finish',
  {csrf: b.dataset.csrf, id: b.dataset.passkeyPair, code: document.getElementById('pair-' + b.dataset.passkeyPair).value}));
const add = document.querySelector('[data-passkey-add]');
if (add) add.addEventListener('click', async () => {
  try {
    say('Waiting for your device...');
    const csrf = add.dataset.csrf;
    const o = await post('/console/passkey/register-begin', {csrf});
    const c = await navigator.credentials.create({publicKey: {challenge: u2b(o.challenge), rp: {id: o.rpId, name: 'HaiveMind'}, timeout: 60000,
      user: {id: new TextEncoder().encode('owner'), name: 'owner', displayName: o.name}, pubKeyCredParams: [{type: 'public-key', alg: -7}],
      excludeCredentials: o.exclude.map(id => ({type: 'public-key', id: u2b(id)})), attestation: 'none',
      authenticatorSelection: {residentKey: 'preferred', userVerification: 'required'}}});
    await post('/console/passkey/register-finish', {csrf, data: JSON.stringify({clientDataJSON: b2u(c.response.clientDataJSON),
      attestationObject: b2u(c.response.attestationObject), name: (document.getElementById('pk-name') || {}).value || ''})});
    location.reload();
  } catch (x) { say(x.message || 'Cancelled.'); }
});
})();
"""


def host_in(host, hosts):
    return any(host == p or (p.endswith(":*") and host.rpartition(":")[0] == p[:-2]) for p in hosts)


def mount(app, store, link, hosts, remote=False, tailscale_users=(), owner="Owner", tailscale_auto=False, tailscale_socket=False, origins=()):
    """Add /console routes to the fleet app. remote=False: loopback clients only, no proxied requests, except
    requests Tailscale Serve proxies from one of tailscale_users (its Tailscale-User-Login header; never Funnel)."""
    store.db.executescript(SCHEMA)
    pair.setup(store)
    origins = tuple(o.rstrip("/") for o in origins)  # the public addresses passkeys and forms may come from, e.g. https://host:28900
    tailscale_auto = tailscale_auto and tailscale_socket  # no code needed only when the identity cannot be faked: socket mode
    rooms_url = os.environ.get("HAIVEMIND_ROOMS_URL", "http://127.0.0.1:8910").rstrip("/")
    opened = []

    def rooms():
        if not opened and (link.dir / "rooms.db").exists():
            opened.append(Rooms(link.dir))
        return opened[0] if opened else None

    def same_origin(req):
        o = req.headers.get("origin")
        return not o or o == f"{scheme(req)}://{req.headers['host']}" or o in origins

    def host_ok(host):
        return host_in(host, hosts)

    def guard(fn, auth=True):
        async def ep(req):
            peer = req.client.host if req.client else ""
            proxied = any(k in req.headers for k in ("x-forwarded-for", "forwarded", "tailscale-user-login"))
            # Serve sets the login of the tailnet user; Funnel (public) traffic has no login. With a Serve socket
            # the login is believed only from that socket (tailscaled's uid); a loopback TCP header is then ignored.
            local = peer == SERVE_PEER if tailscale_socket else peer in ("127.0.0.1", "::1")
            req.state.tailnet = (local and req.headers.get("tailscale-user-login") in tailscale_users
                                 and "tailscale-funnel-request" not in req.headers)
            local = local or peer in ("127.0.0.1", "::1")
            if not remote and not req.state.tailnet and (not local or proxied):
                return resp(layout("Refused", "", "<h1>The console answers loopback clients only</h1>", theme=theme_of(req)), 403)
            # Serve sends Host: localhost over a unix socket, with no port; that is accepted only from the Serve peer itself
            if not (host_ok(req.headers.get("host", "")) or (peer == SERVE_PEER and req.headers.get("host") == "localhost")):
                print(f"console refused Host header {req.headers.get('host', '')[:80]!r}; allowed_hosts decides which are accepted", file=sys.stderr, flush=True)
                return resp(layout("Refused", "", "<h1>Unknown Host header</h1>", theme=theme_of(req)), 403)
            if not auth:
                return await fn(req)
            sid = req.cookies.get(COOKIE, "")
            row = store.db.execute("select csrf from console_session where sid_hash=? and expires>?",
                                   (h(sid), time.time())).fetchone() if sid else None
            if not row and tailscale_auto and req.state.tailnet and req.method == "GET":
                # opt-in: Tailscale Serve already proved who this is, and the login is on the owner list
                store.audit("console_login", None, ACTOR, method="tailscale", tailscale_user=req.headers["tailscale-user-login"])
                return open_session(req)
            if not row:
                who = f"Tailscale Serve says you are {req.headers['tailscale-user-login']}. Automatic sign-in is off." if req.state.tailnet else ""
                return resp(layout("Signed out", "", signin_body(who), theme=theme_of(req)), 401)
            s, f = {"csrf": row["csrf"], "sid": sid, "owner": owner, "theme": theme_of(req), "path": req.url.path + (f"?{req.url.query}" if req.url.query else "")}, {}
            if req.method == "POST":
                if not same_origin(req):
                    return resp(layout("Refused", "", "<h1>Cross-origin form refused</h1>", s), 403)
                if int(req.headers.get("content-length") or 0) > MAX_FORM:
                    return resp(layout("Refused", "", "<h1>Form too large</h1>", s), 413)
                f = {k: str(v) for k, v in (await req.form()).items()}
                if not hmac.compare_digest(f.get("csrf", ""), s["csrf"]):
                    return resp(layout("Refused", "", "<h1>Form expired</h1><p>Reload the page and try again.</p>", s), 403)
            return await fn(req, s, f)
        return ep

    # ---------- login ----------
    def signin_body(note=""):
        totp = store.db.execute("select 1 from console_totp").fetchone()
        keys = origins and store.db.execute("select 1 from console_passkey").fetchone()
        msg = f"<p class=err>{e(note)}</p>" if note else ""
        if not totp and not keys:
            return ("<h1>Signed out</h1>" + msg +
                    "<p>Run <span class=mono>haivemind console</span> in a terminal on this machine for a one-time login link.</p>"
                    "<p class=muted>Once you are in, Settings, Sign-in sets up a passkey or an authenticator app so the next sign-in needs no terminal.</p>")
        out = "<h1>Sign in</h1>" + msg
        if keys:
            out += ("<p><button id=pk-login class=primary data-passkey-login>Sign in with a passkey</button></p><p id=pk-msg class=muted></p>"
                    "<script src=/console/passkey.js></script>")
        if totp:
            out += ("<form method=post action=/console/login><p><label>6-digit code from your authenticator app, or a recovery code<br>"
                    "<input name=code autocomplete=one-time-code maxlength=20 required></label></p><p><button>Sign in</button></p></form>")
        return out + ("<p class=muted>Lost them all? Run <span class=mono>haivemind console</span> in a terminal on this machine "
                      "for a one-time link.</p>")

    def start_session():
        now = time.time()
        sid = secrets.token_urlsafe(32)
        store.db.execute("delete from console_session where expires<?", (now,))
        store.db.execute("insert into console_session values(?,?,?)", (h(sid), secrets.token_urlsafe(24), now + SESSION_HOURS * 3600))
        return sid

    def attach(r, req, sid):
        r.set_cookie(COOKIE, sid, SESSION_HOURS * 3600, path="/console", httponly=True, samesite="strict",
                     secure=scheme(req) == "https")
        return r

    def open_session(req):
        return attach(RedirectResponse("/console", 303, headers=HDRS), req, start_session())

    # ---------- passkeys (WebAuthn) ----------
    def jerr(msg, code=400):
        return JSONResponse({"error": msg}, code, headers=HDRS)

    def pk_origin(req):
        o = req.headers.get("origin", "").rstrip("/")
        if o not in origins:
            raise PasskeyError("Passkeys are not set up for this address. Add it to console_origins in config.toml.")
        return o

    def new_chal(kind):
        now = time.time()
        store.db.execute("delete from console_challenge where expires<?", (now,))
        if store.db.execute("select count(*) from console_challenge").fetchone()[0] >= 100:
            store.db.execute("delete from console_challenge where challenge in (select challenge from console_challenge order by expires limit 50)")
        ch = passkey.new_challenge()
        store.db.execute("insert into console_challenge values(?,?,?)", (ch, kind, now + 120))
        return ch

    def read_data(f, kind):
        """Parse the browser's JSON, spend its challenge, check clientDataJSON. -> (data, rp_id, raw client data)."""
        d = json.loads(f.get("data", ""))
        ch = json.loads(passkey.unb64u(d["clientDataJSON"])).get("challenge", "")
        if store.db.execute("delete from console_challenge where challenge=? and kind=? and expires>?", (ch, kind, time.time())).rowcount != 1:
            raise PasskeyError("That took too long. Try again.")
        _, rp, raw = passkey.client_data(d["clientDataJSON"], "webauthn." + ("create" if kind == "create" else "get"), ch, origins)
        return d, rp, raw

    def pk_verify(d, rp, raw):
        row = store.db.execute("select * from console_passkey where cred_id=?", (str(d.get("id", "")),)).fetchone()
        if not row:
            raise PasskeyError("That passkey is not registered here.")
        count = passkey.verify_assertion(passkey.unb64u(row["x"]), passkey.unb64u(row["y"]), rp, d["authenticatorData"], raw,
                                         d["signature"], row["count"])
        store.db.execute("update console_passkey set count=?, used=? where cred_id=?", (count, time.time(), row["cred_id"]))

    async def pk_login_begin(req):
        try:
            o = pk_origin(req)
        except PasskeyError as x:
            return jerr(str(x))
        ids = [r["cred_id"] for r in store.db.execute("select cred_id from console_passkey")]
        if not ids:
            return jerr("No passkey is set up.")
        return JSONResponse({"challenge": new_chal("get"), "rpId": passkey.rp_id_of(o), "allow": ids}, headers=HDRS)

    async def pk_login_finish(req):
        try:
            pk_origin(req)
            if int(req.headers.get("content-length") or 0) > 16384:
                raise PasskeyError("too large")
            f = {k: str(v) for k, v in (await req.form()).items()}
            d, rp, raw = read_data(f, "get")
            pk_verify(d, rp, raw)
        except (PasskeyError, KeyError, ValueError, TypeError, AttributeError) as x:
            if failed(req.scope):
                return jerr("Too many attempts. Wait a minute, then try again.", 429)
            store.audit("console_login_fail", None, ACTOR, method="passkey")
            return jerr(str(x) if isinstance(x, PasskeyError) else "That did not work.", 403)
        store.audit("console_login", None, ACTOR, method="passkey",
                    **({"tailscale_user": req.headers["tailscale-user-login"]} if req.state.tailnet else {}))
        return attach(JSONResponse({"to": "/console"}, headers=HDRS), req, start_session())

    async def pk_reg_begin(req, s, f):
        try:
            o = pk_origin(req)
        except PasskeyError as x:
            return jerr(str(x))
        ids = [r["cred_id"] for r in store.db.execute("select cred_id from console_passkey")]
        return JSONResponse({"challenge": new_chal("create"), "rpId": passkey.rp_id_of(o), "name": owner, "exclude": ids}, headers=HDRS)

    async def pk_reg_finish(req, s, f):
        try:
            pk_origin(req)
            d, rp, _ = read_data(f, "create")
            cred, x, y, count = passkey.read_registration(d["attestationObject"], rp)
            cid = passkey.b64u(cred)
            if store.db.execute("select 1 from console_passkey where cred_id=?", (cid,)).fetchone():
                raise PasskeyError("That passkey is already added.")
            name = re.sub(r"[^\w .@-]", "", str(d.get("name", "")))[:40].strip() or "Passkey"
            store.db.execute("insert into console_passkey values(?,?,?,?,?,?,null)", (cid, passkey.b64u(x), passkey.b64u(y), count, name, time.time()))
        except (PasskeyError, KeyError, ValueError, TypeError, AttributeError) as x:
            return jerr(str(x) if isinstance(x, PasskeyError) else "That did not work.", 400)
        store.audit("console_passkey_add", None, ACTOR)
        return JSONResponse({"ok": True}, headers=HDRS)

    # ---------- a new machine: the code, then a fresh passkey touch for exactly that request. A session is not enough. ----------
    async def pair_begin(req, s, f):
        try:
            o = pk_origin(req)
            ids = [r["cred_id"] for r in store.db.execute("select cred_id from console_passkey")]
            if not ids:
                raise PasskeyError("No passkey is set up.")
            r = pair.find(store, f.get("code", ""), ACTOR)
            if str(r["id"]) != f.get("id"):
                raise ValueError("That code belongs to another machine in the list.")
            why = pair.blocked(store, r["machine"], r["pubkey"])
            if why:
                raise ValueError(why)
        except ValueError as x:
            return jerr(str(x), 403)
        return JSONResponse({"challenge": new_chal(f"pair:{r['id']}"), "rpId": passkey.rp_id_of(o), "allow": ids}, headers=HDRS)

    async def pair_finish(req, s, f):
        try:
            pk_origin(req)
            pid = int(f.get("id", ""))
            pk_verify(*read_data(f, f"pair:{pid}"))
        except (PasskeyError, KeyError, ValueError, TypeError, AttributeError) as x:
            if failed(req.scope):
                return jerr("Too many attempts. Wait a minute, then try again.", 429)
            return jerr(str(x) if isinstance(x, PasskeyError) else "That did not work.", 403)
        try:
            pair.approve(store, pid, ACTOR)
        except ValueError as x:
            return jerr(str(x), 409)
        return JSONResponse({"to": "/console"}, headers=HDRS)

    async def pair_deny(req, s, f):
        with contextlib.suppress(ValueError):  # already decided or not a number: the list shows what is left
            pair.deny(store, int(f.get("id", "")), ACTOR)
        return RedirectResponse("/console", 303, headers=HDRS)

    def pair_cards(s):
        keys = origins and store.db.execute("select 1 from console_passkey").fetchone()
        out = ""
        for r in pair.waiting(store):
            ok = (f'<input id="pair-{r["id"]}" autocomplete="off" maxlength="12" placeholder="pairing code" aria-label="Pairing code"> '
                  f'<button class="primary" data-passkey-pair="{r["id"]}" data-csrf="{e(s["csrf"])}">Approve with passkey</button>' if keys else
                  '<span class="muted">Approve at a terminal on the server: <span class="mono">haivemind approve &lt;code&gt;</span>. '
                  'To approve here, add a passkey in Settings.</span>')
            out += (f'<section class="card pad needs"><div class="needs-row"><div class="what"><strong>{e(r["machine"])}</strong> wants to join your fleet'
                    f'<div class="muted">Key fingerprint <span class="mono">{e(r["fingerprint"])}</span>, from {e(r["src"])}, asked {when(r["created"])}. '
                    'Approve only if the name and the fingerprint match what that machine shows. It gets full access to your memories.</div></div>'
                    f'{ok}{form(s, "/console/pair/deny", hidden(id=r["id"]) + "<button class=danger>Deny</button>", "inline")}</div></section>')
        return out + ('<p id="pk-msg" class="muted" role="status"></p><script src="/console/passkey.js"></script>' if out and keys else "")

    async def passkey_js(req):
        return Response(PASSKEY_JS, media_type="text/javascript", headers=HDRS)

    async def signin(req):
        """The sign-in page and its code form. Only answers when an authenticator or a passkey was set up."""
        if not store.db.execute("select 1 from console_totp").fetchone() and not (origins and store.db.execute("select 1 from console_passkey").fetchone()):
            return resp(layout("Signed out", "", signin_body(), theme=theme_of(req)), 401)
        if req.method == "GET":
            return resp(layout("Sign in", "", signin_body(), theme=theme_of(req)), 200)
        if not same_origin(req):
            return resp(layout("Refused", "", "<h1>Cross-origin form refused</h1>", theme=theme_of(req)), 403)
        if int(req.headers.get("content-length") or 0) > 1024:
            return resp(layout("Refused", "", "<h1>Form too large</h1>", theme=theme_of(req)), 413)
        code = str((await req.form()).get("code", ""))[:16]
        verdict = totp_check(store, code)
        if verdict == "off":
            return resp(layout("Signed out", "", signin_body(), theme=theme_of(req)), 401)
        if verdict == "ok":
            store.audit("console_login", None, ACTOR, method="totp",
                        **({"tailscale_user": req.headers["tailscale-user-login"]} if req.state.tailnet else {}))
            return open_session(req)
        if verdict == "locked":
            return resp(layout("Sign in", "", signin_body(f"Closed for {TOTP_LOCK_MINUTES} minutes after repeated wrong codes. "
                                                        "A terminal link still works."), theme=theme_of(req)), 429)
        if failed(req.scope):
            return resp(layout("Sign in", "", signin_body("Too many attempts. Wait a minute, then try again."), theme=theme_of(req)), 429)
        store.audit("console_login_fail", None, ACTOR, method="totp")
        return resp(layout("Sign in", "", signin_body("That code was not right."), theme=theme_of(req)), 403)

    async def login(req):
        now = time.time()
        if store.db.execute("update console_login set used=? where code_hash=? and used is null and expires>?",
                            (now, h(req.path_params["code"]), now)).rowcount != 1:
            if failed(req.scope):
                return resp(layout("Login", "", "<h1>Too many attempts</h1><p class=muted>Wait a minute, then try again.</p>", theme=theme_of(req)), 429)
            store.audit("console_login_fail", None, ACTOR)
            return resp(layout("Login", "", "<h1>This login link is not valid</h1><p class=muted>It was used or it expired. "
                                            "Run <span class=mono>haivemind console</span> for a new one.</p>", theme=theme_of(req)), 403)
        store.audit("console_login", None, ACTOR, **({"tailscale_user": req.headers["tailscale-user-login"]} if req.state.tailnet else {}))
        return open_session(req)

    async def logout(req, s, f):
        store.db.execute("delete from console_session where sid_hash=?", (h(s["sid"]),))
        r = resp(layout("Signed out", "", "<h1>Signed out</h1>", theme=s["theme"]))
        r.delete_cookie(COOKIE, path="/console")
        return r

    async def css(req):
        return Response(CSS, media_type="text/css", headers=HDRS)

    async def favicon(req):
        return Response(FAVICON, media_type="image/svg+xml", headers=HDRS)

    async def set_theme(req, s, f):
        back = f.get("back", "")
        r = RedirectResponse(back if back.startswith("/console") else "/console", 303, headers=HDRS)  # same-site paths only
        if f.get("theme") in ("light", "dark"):
            r.set_cookie(THEME, f["theme"], 400 * 86400, path="/console", httponly=True, samesite="strict",
                         secure=scheme(req) == "https")
        else:
            r.delete_cookie(THEME, path="/console")
        return r

    # ---------- shared fragments ----------
    def mem_rows(ms):
        return [f'<tr><td class="t">{when(m["created_at"])}</td><td class="mono">{e(m["machine"] or "-")}</td>'
                f'<td class="muted">{e(m["category"])}</td><td><a href="/console/memories/{q(m["id"])}">{e(snip(m["content"]))}</a></td></tr>'
                for m in ms]

    def rooms_table(R):
        rows = R.db.execute(
            "select r.name, r.archived, (select count(*) from members m where m.room=r.name and m.status='active') act, "
            "(select count(*) from pending p where p.room=r.name and p.status='waiting') held, (select count(*) from handoffs x "
            "where x.room=r.name and x.status in ('open','claimed','returned')) ho from rooms r order by r.name").fetchall() if R else []
        return table(("Room", "Members", "Held shares", "Open handoffs"), [
            f'<tr><td><span class="dot room" aria-hidden="true"></span><a class="roomlink" href="/console/rooms/{q(r["name"])}">'
            f'{e(r["name"])}</a> <span class="tag room">{"Archived" if r["archived"] else "Shared"}</span></td>'
            f'<td>{r["act"]}</td><td>{r["held"]}</td><td>{r["ho"]}</td></tr>' for r in rows],
            "No rooms. A person creates one: haivemind room create <name> --owner <you>")

    def token_rows(s, actions=True):
        return [f'<tr><td class="who mono">{e(t["machine"])}</td><td class="t">{when(t["created"])}</td><td class="t">{when(t["last_used"])}</td>'
                f'<td class="mono muted">{e(t["last_src"] or "")}</td>'
                + (f'<td class="act">{form(s, "/console/settings/token-revoke", hidden(machine=t["machine"]) + "<button class=danger>Revoke</button>", "inline")}</td>' if actions else "")
                + "</tr>" for t in store.tokens()]

    # ---------- Home ----------
    async def home(req, s, f):
        st, R, needs = store.stats(), rooms(), [pair_cards(s)]
        if R:
            for m in R.db.execute("select room, name from members where status='pending' order by created"):
                needs.append(
                    f'<section class="card pad needs"><div class="needs-row"><div class="what"><strong>{e(m["name"])}</strong> redeemed an invite to '
                    f'<a class="roomlink" href="/console/rooms/{q(m["room"])}">{e(m["room"])}</a><div class="muted">Ask them for the six-digit code '
                    'their page shows, type it here, then approve. Their token does nothing until you do.</div></div>'
                    + form(s, f"/console/rooms/{q(m['room'])}/approve", hidden(member=m["name"]) + '<input name="code" inputmode="numeric" '
                           'autocomplete="off" placeholder="six-digit code" aria-label="Check code" required> <button class="primary">Approve</button>', "inline")
                    + "</div></section>")
            for r in R.db.execute("select room, count(*) n from pending where status='waiting' group by room"):
                needs.append(f'<section class="card pad needs">{r["n"]} share(s) held in <a class="roomlink" href="/console/rooms/{q(r["room"])}">'
                             f'{e(r["room"])}</a>, waiting for you to approve or reject.</section>')
        last = store.recent(limit=1)["memories"]
        about = ('<section class="card pad about"><strong>What this is.</strong> HaiveMind is the shared memory for your AI agents. Your agents '
                 'write and read memories through their connection to it; this console is where you, the owner, watch, search, approve '
                 'shares and manage rooms. <a href="/console/help">How it fits together</a></section>')
        body = "<h1>Home</h1>" + about + (("<h2>Needs you</h2>" + "".join(needs)) if any(needs) else "") + f"""
<div class="grid"><div><h2>Fleet</h2><section class="card pad"><div class="space-head"><strong>Your machines</strong><span class="tag fleet">Private</span></div>
<dl class="facts"><dt>Memories</dt><dd>{st['total_memories']:,} in {len(st['categories'])} categories</dd><dt>Deleted</dt><dd>{st['deleted']:,}</dd>
<dt>Machines</dt><dd>{len(st['machines'])}</dd><dt>Last write</dt><dd>{when(last[0]['updated_at']) if last else '-'}</dd><dt>Search</dt><dd>{e(st['search'])}</dd></dl></section></div>
<div><h2>Rooms</h2><section class="card">{rooms_table(R)}</section></div></div>
<h2>Recent memories</h2><section class="card">{table(("When", "Machine", "Category", "Content"), mem_rows(store.recent(limit=8)["memories"]), "No memories yet.")}</section>
<h2>Machine tokens</h2><section class="card">{table(("Machine", "Created", "Last used", "From"), token_rows(s, False), "No tokens.")}</section>"""
        return resp(layout("Home", "Home", body, s))

    # ---------- Memories ----------
    async def memories(req, s, f, msg=""):
        p, cats = req.query_params, store.stats()["categories"]
        text, cat = p.get("q", ""), p.get("category", "")
        off = int(p["offset"]) if p.get("offset", "").isdigit() else 0
        got = store.search(text, cat or None, PAGE, off)
        pg, ms = got["pagination"], got["memories"]

        def at(o):
            return e("/console/memories?" + urllib.parse.urlencode({"q": text, "category": cat, "offset": o}))
        opts = "".join(f'<option value="{e(c)}"{" selected" if c == cat else ""}>{e(c)} ({n})</option>' for c, n in cats.items())
        pager = ((f'<a class="btn" href="{at(max(0, off - PAGE))}">Newer</a> ' if off else "")
                 + (f'<a class="btn" href="{at(off + PAGE)}">Older</a>' if pg["has_more"] else ""))
        body = f"""<h1>Memories</h1>{msg}<form method="get" action="/console/memories" class="toolbar">
<div><label for="q">Search</label><input id="q" name="q" value="{e(text)}" size="40"></div>
<div><label for="cat">Category</label><select id="cat" name="category"><option value="">any</option>{opts}</select></div><button>Search</button></form>
<section class="card">{table(("When", "Machine", "Category", "Content"), mem_rows(ms), "No memories match.")}
<div class="pad pager"><span>{pager}</span><span class="muted">{off + 1 if ms else 0}-{off + len(ms)} of {pg['total']}</span></div></section>"""
        return resp(layout("Memories", "Memories", body, s))

    async def memory(req, s, f, msg=""):
        m = store.get(req.path_params["mid"])
        if not m:
            return resp(layout("Not found", "Memories", f"<h1>No such memory</h1>{msg}", s), 404)
        url = f"/console/memories/{q(m['id'])}"
        hist = m["metadata"].get("update_history") if isinstance(m["metadata"], dict) else None
        edits = f"<dt>Edits</dt><dd>{len(hist)} since it was saved</dd>" if isinstance(hist, list) and hist else ""
        edit = ('<label for="c">Content</label><textarea id="c" name="content" rows="12">\n' + e(m["content"]) + "</textarea>"
                f'<div class="row"><div><label for="ct">Category</label><input id="ct" name="category" value="{e(m["category"])}"></div>'
                f'<div><label for="tg">Tags, comma separated</label><input id="tg" name="tags" size="40" value="{e(", ".join(m["tags"]))}"></div></div>'
                '<button class="primary">Save</button>')
        body = f"""<h1><a class="crumb" href="/console/memories">Memories /</a> <span class="mono">{e(m['id'])}</span></h1>{msg}
<section class="card pad"><dl class="facts"><dt>Machine</dt><dd class="mono">{e(m['machine'] or '-')}</dd><dt>Category</dt><dd>{e(m['category'])}</dd>
<dt>Tags</dt><dd>{e(', '.join(m['tags'])) or '-'}</dd><dt>Created</dt><dd>{when(m['created_at'])}</dd><dt>Updated</dt><dd>{when(m['updated_at'])}</dd>
{edits}</dl></section>
<h2>Content</h2><section class="card pad"><pre>{e(m['content'])}</pre></section>
<details class="card pad"><summary>Raw metadata</summary><pre>{e(json.dumps(m['metadata'], ensure_ascii=False, indent=2))}</pre></details>
<h2>Edit</h2>{form(s, url + '/edit', edit, 'card pad stack')}
<h2>Delete</h2>{form(s, url + '/delete', '<p class="muted">Soft delete: hidden from search and agents, kept in fleet.db, recorded in the audit chain.</p><button class="danger">Delete</button>', 'card pad')}"""
        return resp(layout(m["id"], "Memories", body, s))

    async def mem_edit(req, s, f):
        mid = req.path_params["mid"]
        content, cat = f.get("content", "").replace("\r\n", "\n"), f.get("category", "").strip() or "global"
        tags = [t.strip() for t in f.get("tags", "").split(",") if t.strip()]
        store.update(mid, content, tags, None, cat, None, ACTOR, sign_with=_console_signing_key())
        back = store.get(mid)
        ok = bool(back) and (back["content"], back["category"], back["tags"]) == (content, cat, tags)
        return await memory(req, s, f, flash("Saved. Read back from fleet.db: matches what you sent." if ok else
                                             "Not saved: read back differs. Content must be 1 byte to 1 MiB.", not ok))

    async def mem_delete(req, s, f):
        ok = store.delete(req.path_params["mid"], reason="deleted in console", machine=ACTOR)
        return await memories(req, s, f, flash("Deleted (soft)." if ok else "No such memory.", not ok))

    # ---------- Rooms ----------
    async def rooms_page(req, s, f):
        return resp(layout("Rooms", "Rooms", f"<h1>Rooms</h1><section class='card'>{rooms_table(rooms())}</section>", s))

    async def room(req, s, f, msg="", once=""):
        R, name = rooms(), req.path_params["room"]
        r = R.db.execute("select * from rooms where name=?", (name,)).fetchone() if R else None
        if not r:
            return resp(layout("Not found", "Rooms", f"<h1>No such room</h1>{msg}", s), 404)
        base, n = f"/console/rooms/{q(name)}", R.db.execute("select count(*) from memories where room=? and deleted is null", (name,)).fetchone()[0]
        band = f"""<section class="roomband" aria-label="Room summary"><div class="roomband-in"><div class="left">
<h1><a class="crumb" href="/console/rooms">Rooms /</a> {e(name)} <span class="tag room">{"Archived" if r["archived"] else "Shared"}</span></h1>
<div class="facts"><span>Endpoint <b class="mono">{e(rooms_url)}/mcp</b></span><span>Memories <b>{n}</b></span>
<span>Created <b>{when(r["created"])[:10]}</b></span><span>Owner <b>{e(r["owner"])}</b></span></div></div></div></section>"""
        rows = []
        for m in R.members(name):
            who = hidden(member=m["name"])
            if m["role"] == "owner":
                act, exp = '<span class="muted">owner</span>', "never"
            elif m["status"] == "pending":
                act, exp = (form(s, base + "/approve", who + '<input name="code" inputmode="numeric" autocomplete="off" placeholder="six-digit code" '
                                 'aria-label="Check code" required size="10"> <button class="primary">Approve</button>', "inline") + " "
                            + form(s, base + "/revoke", who + '<button class="danger">Reject</button>', "inline")), "-"
            elif m["status"] == "active":
                act, exp = (form(s, base + "/renew", who + "<button>Renew</button>", "inline") + " "
                            + form(s, base + "/revoke", who + '<button class="danger">Revoke</button>', "inline")), when(m["expires"])
            else:
                act, exp = "", "-"
            rows.append(f'<tr><td class="who">{e(m["name"])}</td><td>{e(m["role"])}</td><td><span class="state {e(m["status"])}">{e(m["status"].title())}</span></td>'
                        f'<td class="t">{when(m["last_used"])} {e((m["last_src"] or "").strip("?"))}</td><td class="t">{exp}</td><td class="act">{act}</td></tr>')
        invite = form(s, base + "/invite", '<div><label for="inv">Name in this room</label><input id="inv" name="member" autocomplete="off" required></div>'
                      '<div><label for="role">Role</label><select id="role" name="role"><option value="member">member (read and write)</option>'
                      '<option value="reader">reader (read only)</option></select></div><button class="primary">Create invite</button>'
                      '<p class="hint">Creates a one-time link, valid 24 hours, shown once. Send it yourself. Access starts only after you approve the check code.</p>',
                      "invite pad")
        try:
            pol = R.policy(name)
        except OSError:
            pol = {}
        held = "".join(
            f'<section class="card pad held"><div class="space-head"><strong>{e(held_summary(p)[0])}</strong>'
            f'<span class="mono muted">{e(p["id"])} {when(p["created"])}</span></div><p class="muted">Held for you because:</p><ul class="why">'
            + "".join(f"<li>{e(why(x, p['by_member'], pol))}</li>" for x in p["reasons"])
            + f'</ul><pre>{e(held_summary(p)[1])}</pre>'
            + form(s, base + "/share", hidden(pending=p["id"]) + '<button class="primary" name="decision" value="approve">Approve</button> '
                   '<button class="danger" name="decision" value="reject">Reject</button>') + "</section>"
            for p in R.pending_list(name)) or '<section class="card pad muted">Nothing held.</section>'
        hos = R.db.execute("select * from handoffs where room=? and status in ('open','claimed','returned') order by created desc", (name,)).fetchall()
        ho = table(("Id", "Status", "From, to", "Title", "Updated"), [
            f'<tr><td class="t">{e(x["id"])}</td><td><span class="state {e(x["status"])}">{e(x["status"].title())}</span></td>'
            f'<td>{e(x["from_member"])}<span class="arrow" aria-label="to">&rarr;</span>{e(x["to_member"])}</td>'
            f'<td><details><summary>{e(x["title"])}</summary><pre>{e(R._handoff(x)["handoff_md"])}</pre></details></td>'
            f'<td class="t">{when(x["updated"])}</td></tr>' for x in hos], "No open handoffs.")
        body = f"""{msg}{once}<h2>Members</h2><section class="card">{table(("Name", "Role", "Status", "Last used", "Token expires", ""), rows)}{invite}</section>
<h2>Held shares</h2>{held}<h2>Open handoffs</h2><section class="card">{ho}</section>
<p class="muted">Content here was written by room members and their AIs. It is shown as text, never run.</p>"""
        return resp(layout(name, "Rooms", body, s, band))

    async def room_post(req, s, f):
        R, name, act = rooms(), req.path_params["room"], req.path_params["act"]
        member, msg, once = f.get("member", ""), "", ""
        if not R:
            return await room(req, s, f)
        try:
            if act == "invite":
                if not re.fullmatch(r"[\w.-]{1,40}", member):
                    raise Denied("name: 1 to 40 letters, digits, dot, dash, underscore")
                code = R.invite(name, member, f.get("role", "member"), ACTOR)
                once = (f'<section class="card pad needs"><strong>One-time link for {e(member)}</strong>, valid 24 hours. Shown once: copy it now and '
                        f'send it over a channel you already trust.<pre class="once">{e(rooms_url)}/join/{e(code)}</pre><p class="muted">When they '
                        'accept, their page shows a six-digit code. Get it from them, then approve them below.</p></section>')
            elif act == "approve":
                R.approve(name, member, f.get("code", ""), ACTOR)
                msg = f"{member} is active in {name}."
            elif act == "revoke":
                if f.get("sure") != "yes":
                    return resp(layout("Revoke", "Rooms", confirm(s, f"/console/rooms/{q(name)}/revoke", f"/console/rooms/{q(name)}", f"Revoke {member} from {name}. Their token "
                                       "stops working now. Copies they already made are not recalled.", "Revoke", member=member), s))
                msg = f"Revoked {R.revoke(name, member, ACTOR)} seat(s) for {member}."
            elif act == "renew":
                msg = f"Renewed {R.renew(name, member, ACTOR)} seat(s) for {member}, 90 days from now."
            elif act == "share":
                pid = f.get("pending", "")
                p = R.db.execute("select room from pending where id=?", (pid,)).fetchone()
                if not p or p["room"] != name:
                    raise Denied("no such waiting item in this room")
                yes = f.get("decision") == "approve"
                got = R.pending_decide(pid, yes, ACTOR)
                msg = f"Approved {pid}: {json.dumps(got)}" if yes else f"Rejected {pid}."
            else:
                raise Denied("unknown action")
        except Denied as x:
            return await room(req, s, f, flash(str(x), True))
        return await room(req, s, f, flash(msg), once)

    # ---------- Audit ----------
    async def audit(req, s, f):
        body = "<h1>Audit</h1>"
        for label, x in [("Fleet", store)] + ([("Rooms", rooms())] if rooms() else []):
            ok, at = x.audit_verify()
            rows = x.db.execute("select * from audit order by seq desc limit 100").fetchall()
            body += (f'<h2>{label} chain</h2><p class="{"ok" if ok else "bad"}">'
                     + (f"Verifies, {len(rows) and rows[0]['seq']} rows. Head <span class=mono>{e(at[:16])}</span>" if ok else f"BROKEN at row {at}")
                     + '</p><section class="card">' + table(("When", "Who", "What happened", "Detail"), [
                         f'<tr><td class="t">{when(r["ts"])}</td><td>{e(who_is(r["actor"]))}</td>'
                         f'<td>{e(sentence(r["event"], r["room"], json.loads(r["detail"] or "{}"), r["actor"]))}</td><td class="muted">{raw_detail(r["detail"])}</td></tr>'
                         for r in rows]) + "</section>")
        return resp(layout("Audit", "Audit", body, s))

    # ---------- Settings ----------
    def passkey_card(s):
        rows = store.db.execute("select cred_id, name, created, used from console_passkey order by created").fetchall()
        if not origins:
            return ('<section class="card pad stack"><p class="muted">Passkeys (a touch, Face ID or a security key) need the console\'s web address '
                    'in <span class="mono">console_origins</span> in config.toml, for example <span class="mono">["https://your-host.ts.net"]</span>. '
                    'Then restart.</p></section>')
        t = table(("Passkey", "Added", "Last used", ""), [(f"<tr><td>{e(r['name'])}</td><td>{when(r['created'])}</td><td>{when(r['used'])}</td><td class=\"act\">"
                  + form(s, "/console/settings/passkey-remove", hidden(id=r["cred_id"]) + "<button class=danger>Remove</button>", "inline") + "</td></tr>")
                  for r in rows], "No passkeys yet.") if rows else ""
        return (f'<section class="card pad stack">{t}<p><label>Name <input id="pk-name" maxlength="40" placeholder="My phone"></label> '
                f'<button class="primary" data-passkey-add data-csrf="{e(s["csrf"])}">Add a passkey on this device</button></p><p id="pk-msg" class="muted"></p>'
                '<script src="/console/passkey.js"></script></section>')

    def signin_card(s):
        on = store.db.execute("select 1 from console_totp").fetchone()
        left = store.db.execute("select count(*) from console_recovery where used is null").fetchone()[0]
        if not on:
            return ('<section class="card pad stack"><p>Sign-in today is the one-time link from <span class="mono">haivemind console</span>. '
                    'Set up an authenticator app and you can sign in from the browser with a 6-digit code instead, no terminal.</p>'
                    + form(s, "/console/settings/totp-start", '<button class="primary">Set up an authenticator app</button>') + "</section>")
        return (f'<section class="card pad stack"><p>Authenticator sign-in is on. Recovery codes left: <strong>{left}</strong>. Five wrong codes in a row close '
                f'the form for {TOTP_LOCK_MINUTES} minutes.</p><div class="row">'
                + form(s, "/console/settings/totp-start", '<button>Replace the authenticator</button>', "inline")
                + form(s, "/console/settings/recovery-new", '<button>Make new recovery codes</button>', "inline")
                + form(s, "/console/settings/totp-off", '<button class="danger">Turn off</button>', "inline") + "</div></section>")

    async def settings(req, s, f, msg="", once=""):
        R = rooms()
        pol = "".join(f'<h3>Room {e(p.stem)}</h3><section class="card pad">{policy_facts(p)}'
                      f'<details><summary>The file ({e(p.name)})</summary><pre>{e(p.read_text())}</pre></details></section>'
                      for p in sorted((link.dir / "policy").glob("*.toml"))) if R else ""
        add = form(s, "/console/settings/token-add", '<div><label for="m">Machine name</label><input id="m" name="machine" autocomplete="off" required></div>'
                   '<button class="primary">Add machine token</button><p class="hint">Creates a token for one machine and shows it once, with the line that connects an agent there. '
                   'Or run <span class="mono">haivemind connect &lt;claude|hermes|omp|codex|json&gt; &lt;machine&gt;</span> on this server.</p>', "invite pad")
        body = f"""<h1>Settings</h1>{msg}{once}<h2>Machine tokens</h2><p class="muted">Each machine that runs an agent has its own token. It is how that machine proves it may use this HaiveMind.
Tokens named <span class="mono">legacy-*</span> were carried over when this fleet was upgraded from 2.x. They work like any other; revoke one once nothing uses it.</p>
<section class="card">{table(("Machine", "Created", "Last used", "From", ""), token_rows(s), "No tokens.")}{add}</section>
<h2>Sign-in</h2>{signin_card(s)}<h3>Passkeys</h3>{passkey_card(s)}
<h2>This install</h2><section class="card pad"><dl class="facts"><dt>Version</dt><dd>{e(__version__)}</dd><dt>This machine</dt><dd>{e(socket.gethostname())}</dd>
<dt>Back up</dt><dd>Stop both servers, copy both data folders (listed under Advanced), or run <span class="mono">haivemind export backup.jsonl</span> for the memories.</dd></dl>
<details><summary>Advanced: where the data lives</summary><dl class="facts"><dt>Fleet data</dt><dd class="mono">{e(str(store.dir))}</dd>
<dt>Rooms data</dt><dd class="mono">{e(str(link.dir))}</dd></dl></details></section>
<h2>Room share policy (read only; edit the file)</h2>{pol or '<section class="card pad muted">No rooms.</section>'}"""
        return resp(layout("Settings", "Settings", body, s))

    async def settings_post(req, s, f):
        act, machine = req.path_params["act"], f.get("machine", "").strip()
        try:
            if act == "token-add":
                tok = store.token_add(machine, ACTOR)
                url = f"{scheme(req)}://{req.headers['host']}/mcp"
                cmd = f'claude mcp add --transport http haivemind {url} --header "Authorization: Bearer {tok}"'
                return await settings(req, s, f, once=f'<section class="card pad needs"><strong>Token for {e(machine)}</strong>, shown once. '
                                      f'Store it like a password.<pre class="once">{e(tok)}</pre><p class="muted">On {e(machine)}, in Claude Code, run:</p>'
                                      f'<pre class="once">{e(cmd)}</pre><p class="muted">Other agents: <span class="mono">haivemind connect hermes|omp|codex|json {e(machine)}</span> '
                                      f'on this server prints the matching setup. {e(url)} must be reachable from {e(machine)}.</p></section>')
            if act == "totp-start":
                secret = totp_new()
                return resp(layout("Authenticator", "Settings",
                    f'<h1>Set up an authenticator app</h1><section class="card pad stack"><p>In your authenticator app add an account with this key '
                    f'(time based, 6 digits). Then type the code it shows, to prove it works.</p><pre class="once">{e(secret)}</pre>'
                    f'<p class="muted mono">{e(totp_uri(secret, owner))}</p>'
                    + form(s, "/console/settings/totp-confirm", hidden(secret=secret) +
                           '<div><label for="c">Code from the app</label><input id="c" name="code" inputmode="numeric" autocomplete="off" required></div>'
                           '<button class="primary">Turn on</button>') + "</section>", s))
            if act == "totp-confirm":
                secret, code = f.get("secret", ""), f.get("code", "").strip().replace(" ", "")
                step = int(time.time() // TOTP_STEP)
                ok = [t for t in (step - 1, step, step + 1) if totp_valid_secret(secret) and code.isdigit()
                      and hmac.compare_digest(totp_at(secret, t), code)]
                if not ok:
                    raise ValueError("That code did not match, so nothing changed. Start again and check the app's clock.")
                totp_enable(store, secret, max(ok))
                codes = recovery_codes(store)
                return await settings(req, s, f, once='<section class="card pad needs"><strong>Authenticator sign-in is on.</strong> '
                    'Save these recovery codes somewhere safe, shown once. Each works one time if you lose the app.'
                    f'<pre class="once">{e(chr(10).join(codes))}</pre></section>')
            if act == "recovery-new":
                if not store.db.execute("select 1 from console_totp").fetchone():
                    raise ValueError("Set up an authenticator first.")
                codes = recovery_codes(store)
                return await settings(req, s, f, once='<section class="card pad needs"><strong>New recovery codes.</strong> The old ones no longer work. '
                    f'Shown once.<pre class="once">{e(chr(10).join(codes))}</pre></section>')
            if act == "totp-off":
                if f.get("sure") != "yes":
                    return resp(layout("Turn off", "Settings", confirm(s, "/console/settings/totp-off", "/console/settings",
                                       "Turn off authenticator sign-in. You will need the terminal link to sign in again.", "Turn off"), s))
                return await settings(req, s, f, flash("Authenticator sign-in is off." if totp_off(store) else "It was not on."))
            if act == "passkey-remove":
                if f.get("sure") != "yes":
                    return resp(layout("Remove", "Settings", confirm(s, "/console/settings/passkey-remove", "/console/settings",
                                       "Remove this passkey. It can no longer sign in.", "Remove", id=f.get("id", "")), s))
                n = store.db.execute("delete from console_passkey where cred_id=?", (f.get("id", ""),)).rowcount
                store.audit("console_passkey_remove", None, ACTOR) if n else None
                return await settings(req, s, f, flash("Passkey removed." if n else "No such passkey."))
            if act == "token-revoke":
                if f.get("sure") != "yes":
                    return resp(layout("Revoke", "Settings", confirm(s, "/console/settings/token-revoke", "/console/settings", f"Revoke the token for {machine}. "
                                       "Agents on that machine lose access now.", "Revoke", machine=machine), s))
                return await settings(req, s, f, flash(f"Revoked {store.token_revoke(machine, ACTOR)} token(s) for {machine}."))
            raise ValueError("unknown action")
        except ValueError as x:
            return await settings(req, s, f, flash(str(x), True))

    async def help_page(req, s, f):
        body = """<h1>Help</h1><section class="card pad stack"><h2>What HaiveMind is</h2>
<p>A private memory your AI agents share. An agent on any of your machines can save what it learned and find what another one saved.</p>
<h2>Two surfaces</h2><p><strong>Your agents</strong> put memories in and read them out. They do it through their MCP connection to this server and the
HaiveMind skill; you do not type memories into the console.</p>
<p><strong>This console</strong> is for you, the owner: watch what was saved, search and fix memories, approve or reject shares from rooms, manage
rooms and invites, and add a token for another machine. It is not where agents work, and agents cannot sign in to it.</p>
<h2>Add a machine</h2><p>On the new machine run <span class="mono">haivemind join</span> with this server's address. It shows a pairing code; approve it on Home with your
passkey, or with <span class="mono">haivemind approve</span> at a terminal here. The token goes straight to that machine. To do it by hand instead: Settings, Machine tokens, add a name. The console shows the token once with the line that connects an agent there.</p>
<h2>Share with someone else</h2><p>A room is a separate space shared with another person's agents. Create the room, make an invite on its page, and send them the link yourself.
When they open it they see a six-digit code; you type that code to approve them. Anything their agents send is held for you if a rule says so.</p>
<h2>Where to look</h2><p>Home shows what needs you. Memories searches. Rooms lists shared spaces. Audit is a plain history of who did what. Nothing in the audit holds
memory content, only who, what and how many.</p></section>"""
        return resp(layout("Help", "Help", body, s))

    async def form_only(req, s, f):
        parent = req.url.path.rsplit("/", 1)[0]
        parent = parent if parent.count("/") >= 2 else "/console"
        what = "An invite is created from the room page, with the form under Members." if req.url.path.endswith("/invite") else \
            "This address only takes a submitted form."
        return resp(layout("Nothing here", "", f'<h1>Nothing to open here</h1><section class="card pad"><p>{e(what)}</p>'
                                              f'<p><a class="btn" href="{e(parent)}">Back</a></p></section>', s), 404)

    for path, fn, methods in (("/console", home, ["GET"]), ("/console/memories", memories, ["GET"]),
                              ("/console/memories/{mid}", memory, ["GET"]), ("/console/memories/{mid}/edit", mem_edit, ["POST"]),
                              ("/console/memories/{mid}/delete", mem_delete, ["POST"]), ("/console/rooms", rooms_page, ["GET"]),
                              ("/console/rooms/{room}", room, ["GET"]), ("/console/rooms/{room}/{act}", room_post, ["POST"]),
                              ("/console/audit", audit, ["GET"]), ("/console/help", help_page, ["GET"]), ("/console/settings", settings, ["GET"]),
                              ("/console/settings/{act}", settings_post, ["POST"]),
                              ("/console/passkey/register-begin", pk_reg_begin, ["POST"]), ("/console/passkey/register-finish", pk_reg_finish, ["POST"]), ("/console/pair/begin", pair_begin, ["POST"]),
                              ("/console/pair/finish", pair_finish, ["POST"]), ("/console/pair/deny", pair_deny, ["POST"]), ("/console/logout", logout, ["POST"]),
                              ("/console/theme", set_theme, ["POST"])):
        app.add_route(path, guard(fn), methods=methods)
        if "GET" not in methods:  # someone opened a form address: a console page, not a bare 405
            app.add_route(path, guard(form_only), methods=["GET"])
    app.add_route("/console/login", guard(signin, False), methods=["GET", "POST"])
    app.add_route("/console/login/passkey/begin", guard(pk_login_begin, False), methods=["POST"])
    app.add_route("/console/login/passkey/finish", guard(pk_login_finish, False), methods=["POST"])
    app.add_route("/console/passkey.js", guard(passkey_js, False), methods=["GET"])
    app.add_route("/console/login/{code}", guard(login, False), methods=["GET"])
    app.add_route("/console/style.css", guard(css, False), methods=["GET"])
    app.add_route("/console/favicon.svg", guard(favicon, False), methods=["GET"])


LIGHT = ("--ink:#15171A;--paper:#F6F5F1;--panel:#FFFFFF;--sunk:#F1EFE9;--line:#E3E0D8;--line2:#D2CEC3;--muted:#5F646B;"
         "--honey:#8F5A00;--honey-hi:#D9930D;--room:#0F6B6B;--danger:#A4262C;--ok:#2E6B3E;--on-solid:#FFFFFF;"
         "--glow:rgba(217,147,13,.13);--shadow:0 1px 2px rgba(20,23,26,.05),0 8px 24px -12px rgba(20,23,26,.12);color-scheme:light")
DARK = ("--ink:#ECEAE4;--paper:#0D0F11;--panel:#15181B;--sunk:#1A1E22;--line:#24292E;--line2:#343A41;--muted:#9AA1A8;"
        "--honey:#EBB24C;--honey-hi:#F6CB73;--room:#5CC2BD;--danger:#F08A8E;--ok:#7CC98F;--on-solid:#16130C;"
        "--glow:rgba(235,178,76,.08);--shadow:0 1px 2px rgba(0,0,0,.5),0 10px 28px -14px rgba(0,0,0,.8);color-scheme:dark")
# One palette per theme. data-theme (cookie) wins; without it the system preference decides.
CSS = f""":root{{{LIGHT};--sans:"Inter var",Inter,system-ui,-apple-system,"Segoe UI",Roboto,sans-serif;--mono:ui-monospace,"SF Mono","JetBrains Mono",Menlo,Consolas,monospace;--r:12px}}
:root[data-theme=dark]{{{DARK}}}
@media (prefers-color-scheme:dark){{:root:not([data-theme=light]){{{DARK}}}}}
""" + """*{box-sizing:border-box}html{font-size:15px;-webkit-text-size-adjust:100%}
body{margin:0;min-height:100vh;display:flex;flex-direction:column;color:var(--ink);font-family:var(--sans);line-height:1.5;
  font-feature-settings:"cv11","ss01";-webkit-font-smoothing:antialiased;
  background:radial-gradient(1100px 380px at 50% -160px,var(--glow),transparent 70%) no-repeat,var(--paper)}
a{color:inherit;text-underline-offset:3px;text-decoration-color:var(--line2)}a:hover{text-decoration-color:currentColor}
.mono{font-family:var(--mono);font-size:.9em}.muted{color:var(--muted)}td,.facts,dl.facts{font-variant-numeric:tabular-nums}
::selection{background:var(--glow)}
header.bar{position:sticky;top:0;z-index:5;border-bottom:1px solid var(--line);
  background:color-mix(in srgb,var(--panel) 82%,transparent);backdrop-filter:saturate(1.4) blur(12px)}
.bar-in{max-width:1080px;margin:0 auto;padding:0 24px;display:flex;align-items:center;gap:22px;height:60px}
.mark{display:flex;align-items:center;gap:9px;font-weight:700;font-size:1.06rem;letter-spacing:-.015em;text-decoration:none}.mark b{color:var(--honey);font-weight:700}
.logo{width:26px;height:26px;flex:none;filter:drop-shadow(0 2px 6px var(--glow))}.logo .hx{fill:var(--honey-hi)}
.logo .hi{fill:none;stroke:var(--on-solid);stroke-width:2;stroke-linejoin:round}.logo .hc{fill:var(--on-solid)}
nav{display:flex;gap:2px;flex:1}
nav a{text-decoration:none;padding:6px 12px;border-radius:8px;color:var(--muted);font-weight:500;transition:background .12s,color .12s}
nav a:hover{color:var(--ink);background:var(--sunk)}nav a[aria-current=page]{color:var(--ink);background:var(--sunk);box-shadow:inset 0 0 0 1px var(--line)}
.host{display:inline-flex;align-items:center;gap:7px;color:var(--muted);font-size:.8rem;padding:4px 10px;border:1px solid var(--line);border-radius:999px;background:var(--panel)}
.live{width:7px;height:7px;border-radius:50%;background:var(--ok);box-shadow:0 0 0 3px color-mix(in srgb,var(--ok) 22%,transparent)}
.seg{display:inline-flex;padding:2px;border:1px solid var(--line);border-radius:9px;background:var(--sunk)}
.seg button{border:0;background:transparent;padding:3px 9px;border-radius:7px;font-size:.8rem;color:var(--muted);box-shadow:none}
.seg button:hover{color:var(--ink);background:transparent}.seg button[aria-pressed=true]{background:var(--panel);color:var(--ink);box-shadow:0 1px 2px rgba(0,0,0,.12),inset 0 0 0 1px var(--line)}
main{flex:1;width:100%;max-width:1080px;margin:0 auto;padding:34px 24px 64px}
h1{font-size:1.7rem;line-height:1.2;margin:0 0 22px;font-weight:700;letter-spacing:-.025em}
h2{font-size:.74rem;text-transform:uppercase;letter-spacing:.1em;color:var(--muted);margin:34px 0 10px;font-weight:650}
h3{font-size:.9rem;font-weight:550;margin:16px 0 6px;color:var(--muted)}
.card{background:var(--panel);border:1px solid var(--line);border-radius:var(--r);box-shadow:var(--shadow);overflow-x:auto}
.card+.card{margin-top:12px}.pad{padding:18px 20px}.pad>:first-child{margin-top:0}.pad>:last-child{margin-bottom:0}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:20px}
.needs{border-left:0;background:linear-gradient(90deg,color-mix(in srgb,var(--honey-hi) 14%,var(--panel)),var(--panel) 45%);box-shadow:var(--shadow),inset 3px 0 0 var(--honey-hi)}
.needs-row{display:flex;align-items:center;gap:16px;flex-wrap:wrap}.needs-row .what{flex:1;min-width:260px}
button,.btn{font:inherit;font-size:.92rem;font-weight:550;padding:7px 14px;border-radius:8px;border:1px solid var(--line2);background:var(--panel);color:var(--ink);
  cursor:pointer;text-decoration:none;display:inline-block;box-shadow:0 1px 1px rgba(0,0,0,.04);transition:background .12s,border-color .12s,transform .06s}
button:hover,.btn:hover{background:var(--sunk);border-color:var(--muted)}button:active{transform:translateY(1px)}
button.quiet{border-color:transparent;background:transparent;box-shadow:none;color:var(--muted)}button.quiet:hover{color:var(--ink)}
button.primary{background:linear-gradient(180deg,color-mix(in srgb,var(--honey) 82%,#fff),var(--honey));border-color:var(--honey);color:var(--on-solid);font-weight:650;
  box-shadow:0 1px 0 rgba(255,255,255,.25) inset,0 2px 8px -2px color-mix(in srgb,var(--honey) 55%,transparent)}
button.primary:hover{filter:brightness(1.06)}
button.danger{color:var(--danger);border-color:color-mix(in srgb,var(--danger) 45%,transparent)}
button.danger:hover{background:color-mix(in srgb,var(--danger) 10%,var(--panel));border-color:var(--danger)}
button:focus-visible,a:focus-visible,input:focus-visible,select:focus-visible,textarea:focus-visible{outline:2px solid var(--honey);outline-offset:2px}
.space-head{display:flex;align-items:baseline;justify-content:space-between;gap:12px;margin-bottom:10px}
.tag{font-size:.68rem;font-weight:650;text-transform:uppercase;letter-spacing:.08em;padding:2px 8px;border-radius:999px;vertical-align:middle;
  border:1px solid color-mix(in srgb,currentColor 35%,transparent);background:color-mix(in srgb,currentColor 9%,transparent)}
.tag.fleet{color:var(--muted)}.tag.room{color:var(--room)}
dl.facts{margin:0;display:grid;grid-template-columns:auto 1fr;gap:7px 22px}dl.facts dt{color:var(--muted)}dl.facts dd{margin:0;overflow-wrap:anywhere;font-weight:550}
.ok{color:var(--ok)}.bad{color:var(--danger);font-weight:650}
table{width:100%;border-collapse:collapse}th,td{text-align:left;padding:11px 16px;border-top:1px solid var(--line);vertical-align:middle}
thead th{border-top:0;background:var(--sunk);font-size:.7rem;text-transform:uppercase;letter-spacing:.08em;color:var(--muted);font-weight:650;padding-top:9px;padding-bottom:9px}
tbody tr{transition:background .1s}tbody tr:hover{background:color-mix(in srgb,var(--sunk) 70%,transparent)}
td a{text-decoration:none}td a:hover{text-decoration:underline}
td.t{white-space:nowrap;font-family:var(--mono);font-size:.84em;color:var(--muted)}td.act{text-align:right;white-space:nowrap}
.dot{display:inline-block;width:8px;height:8px;border-radius:50%;margin-right:8px;background:var(--muted)}.dot.room{background:var(--room);box-shadow:0 0 0 3px color-mix(in srgb,var(--room) 20%,transparent)}
.roomlink{color:var(--room);text-decoration:none;font-weight:650}.roomlink:hover{text-decoration:underline}
.roomband{border-bottom:1px solid var(--line);background:linear-gradient(180deg,color-mix(in srgb,var(--room) 10%,var(--panel)),var(--panel));box-shadow:inset 0 3px 0 var(--room)}
.roomband-in{max-width:1080px;margin:0 auto;padding:22px 24px;display:flex;gap:20px;flex-wrap:wrap}.roomband h1{margin:0 0 8px}.roomband .left{flex:1}.roomband+main{padding-top:6px}
.crumb{color:var(--muted);text-decoration:none;font-weight:500}.crumb:hover{color:var(--ink)}
.facts{display:flex;gap:24px;flex-wrap:wrap;color:var(--muted)}.facts b{color:var(--ink);font-weight:550}
.state{font-size:.75rem;font-weight:600;padding:2px 9px;border-radius:999px;white-space:nowrap;border:1px solid color-mix(in srgb,currentColor 35%,transparent);background:color-mix(in srgb,currentColor 10%,transparent)}
.state.active,.state.done{color:var(--ok)}.state.open,.state.pending{color:var(--honey)}.state.claimed{color:var(--room)}.state.revoked{color:var(--danger)}
form.inline{display:inline}form.invite,.toolbar{display:flex;gap:12px;align-items:flex-end;flex-wrap:wrap}form.invite{border-top:1px solid var(--line);background:var(--sunk)}
.toolbar{margin-bottom:16px}.stack>*+*{margin-top:12px}.row{display:flex;gap:16px;flex-wrap:wrap}
label{display:block;font-size:.78rem;font-weight:550;color:var(--muted);margin-bottom:4px}.hint{flex-basis:100%;color:var(--muted);font-size:.86rem;margin:0}
input:not([type=hidden]),select,textarea{font:inherit;padding:7px 11px;border:1px solid var(--line2);border-radius:8px;background:var(--panel);color:var(--ink);
  transition:border-color .12s,box-shadow .12s}
input:not([type=hidden]):focus,select:focus,textarea:focus{border-color:var(--honey);box-shadow:0 0 0 3px var(--glow);outline:0}
textarea{width:100%;font:13px/1.5 var(--mono)}
pre{white-space:pre-wrap;overflow-wrap:anywhere;font:13px/1.55 var(--mono);margin:0}
pre.once{margin:10px 0;padding:12px 14px;border:1px dashed var(--honey);border-radius:8px;background:var(--sunk);user-select:all}
.why{margin:4px 0 0;padding-left:20px}.why li+li{margin-top:4px}
.held pre{margin:12px 0;padding:12px 14px;background:var(--sunk);border:1px solid var(--line);border-radius:8px}
.flash{padding:11px 16px;border:1px solid color-mix(in srgb,var(--ok) 35%,transparent);background:color-mix(in srgb,var(--ok) 8%,var(--panel));border-radius:10px;margin:0 0 16px}
.flash.err{border-color:color-mix(in srgb,var(--danger) 40%,transparent);background:color-mix(in srgb,var(--danger) 8%,var(--panel));color:var(--danger)}
.pager{display:flex;justify-content:space-between;align-items:center;padding:10px 16px;border-top:1px solid var(--line)}details summary{cursor:pointer}
.who{font-weight:650}.arrow{color:var(--muted);padding:0 4px}
footer{max-width:1080px;width:100%;margin:0 auto;padding:18px 24px 30px;color:var(--muted);font-size:.8rem;display:flex;gap:16px;justify-content:space-between;flex-wrap:wrap;border-top:1px solid var(--line)}
.fmark{display:inline-flex;align-items:center;gap:7px;font-weight:600}.fmark .logo{width:16px;height:16px;filter:none}
@media (max-width:760px){.grid{grid-template-columns:1fr}.bar-in{gap:12px;padding:0 14px}nav{overflow-x:auto}.host,.mark span{display:none}main{padding:24px 14px 48px}h1{font-size:1.4rem}}
"""
