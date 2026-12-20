"""Pairing, the new machine's side: make the signing key here, ask, show the code, wait, save the token, set up agents.

The token goes to a 0600 file and from there to the agents. It is never printed and never put on a command line.
"""
import json, os, re, shlex, shutil, subprocess, sys, time, urllib.error, urllib.request
from pathlib import Path
from urllib.parse import urlsplit

from . import sign

POLL_SECONDS = 2
AGENTS = {"hermes": ("HERMES_HOME", "~/.hermes"), "claude": ("CLAUDE_CONFIG_DIR", "~/.claude"),
          "omp": ("PI_CODING_AGENT_DIR", "~/.omp/agent"), "codex": ("CODEX_HOME", "~/.codex")}


class JoinError(Exception):
    """Pairing stopped. The message is safe to show."""


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **kw):
        return None  # a redirect could move the token to another host or to plain http


_open = urllib.request.build_opener(_NoRedirect).open


def client_file():
    return sign.DEFAULT_KEY_DIR().parent / "client.json"


def client():
    try:
        return json.loads(client_file().read_text())
    except (OSError, ValueError):
        return None


def write_private(path, text):
    """Replace a file in one step; 0600 from the first byte."""
    path = Path(path)
    path = path.resolve() if path.is_symlink() else path
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    with open(tmp, "x", opener=lambda f, fl: os.open(f, fl, 0o600)) as f:
        f.write(text)
    os.replace(tmp, path)


def base_url(url):
    u = urlsplit(url if "://" in url else "https://" + url)
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.query or u.fragment:
        raise JoinError(f"{url} is not a server address; use for example https://box.example.ts.net")
    if u.scheme == "http" and u.hostname not in ("127.0.0.1", "::1", "localhost"):
        raise JoinError("plain http would send the token unencrypted; use the https address")
    return f"{u.scheme}://{u.netloc}{u.path.rstrip('/').removesuffix('/mcp')}"


def post(url, body):
    req = urllib.request.Request(url, json.dumps(body).encode(), {"Content-Type": "application/json"})
    try:
        with _open(req, timeout=15) as r:
            return r.status, json.loads(r.read(65536))
    except urllib.error.HTTPError as x:
        try:
            return x.code, json.loads(x.read(65536))
        except ValueError:
            return x.code, {}


def clean(s):
    return re.sub(r"[^\x20-\x7e]", "?", str(s))[:300]  # server text goes to a terminal


def works(url, token):
    try:
        sign._mcp_call(url, token, "get_memory_stats")
        return True
    except (RuntimeError, ValueError, LookupError):
        return False


def pair(url, machine, say=print):
    """Runs the whole exchange. Returns the saved client settings."""
    if not re.fullmatch(r"[A-Za-z0-9][\w.-]{0,63}", machine, re.ASCII):
        raise JoinError("machine name: letters, digits, dot, dash, underscore")
    url, old = base_url(url), client()
    if old and works(old["url"], old["token"]):
        if (old["url"], old["machine"]) != (url, machine):
            raise JoinError(f"this machine already joined {old['url']} as {old['machine']}; revoke that token on its server first")
        say(f"already joined {url} as {machine}")
        return old
    try:
        sign.generate_device_key(machine)
    except FileExistsError:
        pass  # a key from an earlier try stays this machine's key
    priv = sign.load_device_private_key(machine)
    pub, server = sign.public_key_b64(priv), urlsplit(url).netloc

    def signed(action, **f):
        return f | {"server": server, "sig": sign.sign_pair(priv, action, server=server, **f)}
    try:
        code, got = post(url + "/pair/request", signed("request", machine=machine, pubkey=pub))
    except (OSError, ValueError) as x:
        raise JoinError(f"cannot reach {url}: {clean(getattr(x, 'reason', x))}") from None
    if code != 200:
        raise JoinError(f"{url} answered {code}: {clean(got.get('error', 'does this server support pairing?'))}")
    if not re.fullmatch(r"[0-9A-Z]{4}-[0-9A-Z]{4}", str(got.get("code"))) or not isinstance(got.get("id"), str):
        raise JoinError("the server's answer made no sense")
    minutes = min(int(got.get("expires_in", 600)), 3600) // 60
    say(f"\n  Machine:          {machine}\n  Key fingerprint:  {sign.fingerprint(pub)}\n  Pairing code:     {got['code']}   (works once, for {minutes} minutes)\n\n"
        f"On the HaiveMind server run:  haivemind approve {got['code']}\nor approve it with your passkey on the console's Home page. Waiting...")
    ask, deadline = signed("collect", id=got["id"]), time.time() + 2 * minutes * 60 + 60  # the server decides; this only ends a dead wait
    while time.time() < deadline:
        time.sleep(POLL_SECONDS)
        try:
            code, res = post(url + "/pair/collect", ask)
        except (OSError, ValueError):
            continue  # the network blinked, or the server is restarting
        if code == 429 or code >= 500:
            continue
        state = res.get("status")
        if state == "waiting":
            continue
        if state == "approved" and re.fullmatch(r"hvm_f_[\w-]{20,200}", str(res.get("token")), re.ASCII):
            c = {"url": url, "machine": machine, "device_machine": machine, "token": res["token"]}
            write_private(client_file(), json.dumps(c, indent=2) + "\n")
            if not works(url, c["token"]):  # its first use also closes the request on the server
                raise JoinError("the token was saved, but a first call with it failed; run haivemind join again")
            return c
        raise JoinError({"denied": "the owner denied this machine", "expired": "the code expired; run haivemind join again for a new one",
                         "used": "the token for this request was already collected and used. If that was not this machine, revoke it on the server now",
                         "refused": clean(res.get("error", ""))}.get(state, f"the server answered {code}: {clean(res.get('error', ''))}"))
    raise JoinError("no approval came; run haivemind join again for a new code")


# ---------- agents ----------
def agent_home(agent):
    env, default = AGENTS[agent]
    return Path(os.environ.get(env) or default).expanduser()


def detected():
    return [a for a in AGENTS if agent_home(a).is_dir()]


def find(name):
    """An agent's command: on PATH, or in ~/.local/bin, where most of them install and which a bare shell often leaves out."""
    exe = shutil.which(name) or shutil.which(name, path=str(Path.home() / ".local" / "bin"))
    if not exe:
        raise JoinError(f"the {name} command was not found")
    return exe


def run(name, *args):
    r = subprocess.run([find(name), *args], capture_output=True, text=True, stdin=subprocess.DEVNULL, timeout=120)
    if r.returncode:
        raise JoinError(clean((r.stderr or r.stdout).strip() or f"{name} failed"))


def self_cmd():
    exe = shutil.which("haivemind")
    return shlex.join([exe] if exe else [sys.executable, "-m", "haivemind.cli"])


def wire(agent, c):
    """Connect one agent. Returns a line saying what happened."""
    mcp = c["url"] + "/mcp"
    if agent == "hermes":
        find("hermes")  # before the token is written anywhere
        env = agent_home("hermes") / ".env"
        old = env.read_text() if env.exists() else ""
        keep = [x for x in old.splitlines() if not re.match(r"\s*(export\s+)?HAIVEMIND_API_TOKEN\s*=", x)]
        write_private(env, "\n".join(keep + [f"HAIVEMIND_API_TOKEN={c['token']}"]) + "\n")
        for k, v in (("mcp_servers.haivemind.url", mcp), ("mcp_servers.haivemind.headers.Authorization", "Bearer ${HAIVEMIND_API_TOKEN}"),
                     ("memory.haivemind.base_url", mcp), ("memory.haivemind.device_machine", c["device_machine"])):
            run("hermes", "config", "set", k, v)
        if (agent_home("hermes") / "plugins" / "haivemind").is_dir():
            return "connected, and its memory plugin now signs as " + c["device_machine"]
        return "connected. Signing is set, but starts only once the haivemind memory plugin is installed in Hermes"
    if agent == "claude":
        run("claude", "mcp", "add-json", "-s", "user", "haivemind",
            json.dumps({"type": "http", "url": mcp, "headersHelper": self_cmd() + " credential"}))
        return "connected"
    if agent == "omp":
        p = agent_home("omp") / "mcp.json"
        try:
            d = json.loads(p.read_text()) if p.exists() else {}
            d.setdefault("mcpServers", {})["haivemind"] = {"type": "http", "url": mcp, "headers": {"Authorization": f"Bearer {c['token']}"}}
        except (ValueError, AttributeError, TypeError):
            raise JoinError(f"{p} is not the JSON this expects; left as it is") from None
        write_private(p, json.dumps(d, indent=2) + "\n")
        return "connected"
    run("codex", "mcp", "add", "haivemind", "--url", mcp, "--bearer-token-env-var", "HAIVEMIND_TOKEN")
    return f'connected. Add this line to your shell profile: export HAIVEMIND_TOKEN="$({self_cmd()} credential --token)"'


def join(url, machine, agents=None, ask=None, say=print):
    """agents: names to connect; None = offer each agent found here through ask(question), or connect none without ask."""
    c = pair(url, machine, say)
    say(f"\n{c['machine']} is paired with {c['url']}. Token and settings: {client_file()} (0600). Signing identity: {c['device_machine']}.")
    if agents is None:
        agents = [a for a in detected() if ask and ask(f"Connect {a} on this machine? [Y/n] ")]
    from . import skills
    bad = 0
    for a in agents:
        try:
            say(f"{a}: {wire(a, c)}")
            skills.install(a)
        except (JoinError, OSError, subprocess.TimeoutExpired) as x:
            bad += 1
            say(f"{a}: NOT fully set up: {x}")
    if not agents:
        say("No agent was connected. To do it: haivemind join " + c["url"] + " --machine " + c["machine"] + " --agent <" + "|".join(AGENTS) + ">")
    return 1 if bad else 0
