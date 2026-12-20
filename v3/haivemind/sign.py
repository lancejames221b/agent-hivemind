"""Per-device Ed25519 signing for HaiveMind memories.

Each fleet device gets its own keypair. The private key lives only on that
device (0600, under ~/.config/haivemind/keys/ by default) and is never
copied into HaiveMind's own storage or off the device. Only the public key
goes into the fleet's device_keys registry, so a reader anywhere in the
fleet can verify who really wrote a memory without trusting the live
machine= field or a bearer token alone.
"""
import base64
import hashlib
import json
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from cryptography.hazmat.primitives.serialization import (
    Encoding, NoEncryption, PrivateFormat, PublicFormat,
)

def DEFAULT_KEY_DIR():
    """A function, not a constant: read lazily so HAIVEMIND_KEY_DIR can still be honored by a process
    that sets it after this module is first imported (e.g. a test harness running several scenarios
    in one process). A one-shot CLI invocation gets the same answer either way."""
    override = os.environ.get("HAIVEMIND_KEY_DIR")
    return Path(override).expanduser() if override else Path.home() / ".config" / "haivemind" / "keys"
ALG = "ed25519"


def _key_path(machine, key_dir=None):
    d = Path(key_dir).expanduser() if key_dir else DEFAULT_KEY_DIR()
    return d, d / f"{machine}.ed25519"


def generate_device_key(machine, key_dir=None, force=False):
    """Creates a new keypair for this device if one doesn't already exist.
    Returns (private_key_path, pubkey_b64). Refuses to overwrite an existing
    key unless force=True (rotating a key invalidates every past signature
    a reader can no longer check against the old key unless it stays
    registered too)."""
    d, path = _key_path(machine, key_dir)
    d.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    if path.exists() and not force:
        raise FileExistsError(f"{path} already exists; pass force=True to rotate")
    priv = Ed25519PrivateKey.generate()
    raw = priv.private_bytes(Encoding.Raw, PrivateFormat.Raw, NoEncryption())
    path.write_bytes(raw)
    os.chmod(path, 0o600)
    pub = priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    return path, base64.b64encode(pub).decode()


def load_device_private_key(machine, key_dir=None):
    """Raises FileNotFoundError if this device has no key yet -- run
    generate_device_key first. Never logs or returns the raw key material."""
    _, path = _key_path(machine, key_dir)
    raw = path.read_bytes()
    return Ed25519PrivateKey.from_private_bytes(raw)


def public_key_b64(priv):
    return base64.b64encode(priv.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)).decode()


def fingerprint(pubkey_b64):
    """A short, human-checkable stand-in for the full public key, for display only (e.g. `haivemind key list`)."""
    return hashlib.sha256(base64.b64decode(pubkey_b64)).hexdigest()[:16]


def canonical_payload(mid, category, tags, content, machine, created):
    """Deterministic byte encoding of exactly what gets signed: the memory's
    id, category, tags, content, authoring device and write timestamp.
    Field order and separators are fixed so the same inputs always produce
    the same bytes, on any device."""
    doc = {
        "id": mid, "category": category, "tags": list(tags or []),
        "content": content, "machine": machine, "created": created,
    }
    return json.dumps(doc, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def pair_payload(action, /, **fields):
    """What a machine signs while it joins (see pair.py). The prefix keeps it from ever reading as a signed memory."""
    return b"haivemind-pair-v1\n" + json.dumps({"action": action, **fields}, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def sign_pair(priv, action, /, **fields):
    return base64.b64encode(priv.sign(pair_payload(action, **fields))).decode()


def sign_memory(priv, mid, category, tags, content, machine, created):
    sig = priv.sign(canonical_payload(mid, category, tags, content, machine, created))
    return base64.b64encode(sig).decode()


def verify_memory(pubkey_b64, mid, category, tags, content, machine, created, sig_b64):
    """True only if sig_b64 is a valid ed25519 signature, by the key behind
    pubkey_b64, over exactly this (mid, category, tags, content, machine,
    created) tuple. False on any mismatch, bad encoding, or wrong key --
    never raises, so a tampered or corrupt signature just reads as invalid."""
    try:
        pub = Ed25519PublicKey.from_public_bytes(base64.b64decode(pubkey_b64))
        pub.verify(base64.b64decode(sig_b64), canonical_payload(mid, category, tags, content, machine, created))
        return True
    except (InvalidSignature, ValueError, TypeError):
        return False


# ---------- client side: so a device can sign and call store_memory/update_memory without hand-building
# the mid/sig/signed_at arguments itself. No haivemind server-side dependency (no uvicorn/fastmcp) is
# imported here, only stdlib, so a thin client script can use this module on its own. ----------

def _mcp_call(url, token, tool, **args):
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                       "params": {"name": tool, "arguments": {k: v for k, v in args.items() if v is not None}}}).encode()
    req = urllib.request.Request(url.rstrip("/") + "/mcp", body,
                                  {"Authorization": "Bearer " + token, "Content-Type": "application/json",
                                   "Accept": "application/json, text/event-stream"})
    try:
        raw = urllib.request.urlopen(req, timeout=20).read()
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"fleet server answered {e.code}") from e
    except OSError as e:
        raise RuntimeError(f"fleet server not reachable at {url}") from e
    body = raw.decode() if isinstance(raw, bytes) else raw
    if not body.lstrip().startswith("{"):  # SSE: the last data: line carries the JSON-RPC message
        body = [x for x in body.splitlines() if x.startswith("data:")][-1][5:]
    res = json.loads(body)
    if "error" in res:
        raise RuntimeError(res["error"].get("message", "MCP call failed"))
    text = res["result"]["content"][0]["text"]  # these tools return str, so content[].text is authoritative
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return text  # a plain message, e.g. "Memory not found" or an "Error: ..." string


def store_signed_memory(url, token, machine, content, category="global", tags=None, key_dir=None):
    """Signs locally with this device's own key and calls store_memory over the fleet MCP server.
    Only mid, sig and signed_at travel with the request -- never the private key. Raises
    FileNotFoundError if this device has no key yet (run generate_device_key first), or RuntimeError
    if the server rejects the write (e.g. no matching key registered, or a network problem)."""
    priv = load_device_private_key(machine, key_dir)
    mid, signed_at, tags = uuid.uuid4().hex, time.time(), list(tags or [])
    sig = sign_memory(priv, mid, category, tags, content, machine, signed_at)
    result = _mcp_call(url, token, "store_memory", content=content, category=category, tags=tags,
                       mid=mid, sig=sig, signed_at=signed_at)
    if isinstance(result, str) and result.startswith("Error"):
        raise RuntimeError(result)
    return mid


def update_signed_memory(url, token, machine, memory_id, content=None, tags=None, context=None, category=None,
                         metadata=None, key_dir=None):
    """Like store_signed_memory, but for an edit: fetches the memory's current state first, since the
    signature has to cover the exact content/category/tags the server will end up storing, not just
    the fields being changed here."""
    priv = load_device_private_key(machine, key_dir)
    current = _mcp_call(url, token, "retrieve_memory", memory_id=memory_id)
    if not isinstance(current, dict):
        raise RuntimeError(f"memory {memory_id} not found or unreadable: {current}")
    final_content = current["content"] if content is None else content
    final_tags = current["tags"] if tags is None else list(tags)
    final_category = category or current["category"]
    signed_at = time.time()
    sig = sign_memory(priv, memory_id, final_category, final_tags, final_content, machine, signed_at)
    result = _mcp_call(url, token, "update_memory", memory_id=memory_id, content=content, tags=tags,
                       context=context, category=category, metadata=metadata, sig=sig, signed_at=signed_at)
    if isinstance(result, str) and result.startswith(("Error", "Failed")):
        raise RuntimeError(result)
    return result
