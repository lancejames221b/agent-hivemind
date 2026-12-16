"""WebAuthn passkeys for the owner console: ES256 only, attestation "none", user verification required.

No new dependency: `cryptography` already comes with mcp, and the little CBOR the browser sends is decoded here.
Pure functions; console.py owns the routes, the challenge table and the sessions.
"""
import base64, hashlib, json, os

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec

FLAG_UP, FLAG_UV, FLAG_AT = 0x01, 0x04, 0x40
ES256 = -7


class PasskeyError(ValueError):
    """Anything wrong with a registration or sign-in. The message is safe to show."""


def b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def unb64u(s: str) -> bytes:
    try:
        return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))
    except Exception:
        raise PasskeyError("bad encoding")


def cbor(data: bytes, pos: int = 0, depth: int = 0):
    """Decode one CBOR item: ints, byte and text strings, arrays, maps, bool/null. Returns (value, next position)."""
    if depth > 8 or pos >= len(data):
        raise PasskeyError("bad CBOR")
    ib = data[pos]; major, info = ib >> 5, ib & 31; pos += 1
    if info < 24:
        n = info
    elif info in (24, 25, 26, 27):
        size = 1 << (info - 24)
        if pos + size > len(data):
            raise PasskeyError("bad CBOR")
        n = int.from_bytes(data[pos:pos + size], "big"); pos += size
    else:
        if major == 7 and info in (20, 21, 22):
            return {20: False, 21: True, 22: None}[info], pos
        raise PasskeyError("unsupported CBOR")
    if major == 0:
        return n, pos
    if major == 1:
        return -1 - n, pos
    if major in (2, 3):
        if pos + n > len(data):
            raise PasskeyError("bad CBOR")
        raw = data[pos:pos + n]
        return (raw if major == 2 else raw.decode("utf-8", "replace")), pos + n
    if major == 4 or major == 5:
        if n > 64:
            raise PasskeyError("bad CBOR")
        items = []
        for _ in range(n * (2 if major == 5 else 1)):
            v, pos = cbor(data, pos, depth + 1)
            items.append(v)
        if major == 4:
            return items, pos
        return dict(zip(items[::2], items[1::2])), pos
    raise PasskeyError("unsupported CBOR")


def client_data(raw_b64: str, kind: str, challenge: str, origins):
    """Check clientDataJSON and return (origin, rp_id). The challenge is looked up and spent by the caller first."""
    raw = unb64u(raw_b64)
    try:
        cd = json.loads(raw)
    except ValueError:
        raise PasskeyError("bad client data")
    if cd.get("type") != kind or cd.get("challenge") != challenge:
        raise PasskeyError("challenge did not match")
    if cd.get("origin") not in origins:
        raise PasskeyError("this address is not set up for passkeys")
    if cd.get("crossOrigin"):
        raise PasskeyError("cross-origin refused")
    return cd["origin"], rp_id_of(cd["origin"]), raw


def rp_id_of(origin: str) -> str:
    from urllib.parse import urlsplit
    host = urlsplit(origin).hostname
    if not host:
        raise PasskeyError("bad origin")
    return host


def auth_data(ad: bytes, rp_id: str):
    if len(ad) < 37 or ad[:32] != hashlib.sha256(rp_id.encode()).digest():
        raise PasskeyError("wrong site")
    flags, count = ad[32], int.from_bytes(ad[33:37], "big")
    if not flags & FLAG_UP or not flags & FLAG_UV:
        raise PasskeyError("the passkey did not confirm you (touch or face, PIN)")
    return flags, count


def read_registration(attestation_b64: str, rp_id: str):
    """-> (credential id, x, y, sign count) from an attestationObject; attestation statements are not checked ("none")."""
    obj, _ = cbor(unb64u(attestation_b64))
    ad = obj.get("authData") if isinstance(obj, dict) else None
    if not isinstance(ad, bytes):
        raise PasskeyError("bad registration")
    flags, count = auth_data(ad, rp_id)
    if not flags & FLAG_AT or len(ad) < 55:
        raise PasskeyError("no credential in the registration")
    idlen = int.from_bytes(ad[53:55], "big")
    if idlen < 16 or idlen > 1023 or len(ad) < 55 + idlen:
        raise PasskeyError("bad credential id")
    cred_id = ad[55:55 + idlen]
    key, _ = cbor(ad, 55 + idlen)
    if not isinstance(key, dict) or key.get(1) != 2 or key.get(3) != ES256 or key.get(-1) != 1:
        raise PasskeyError("only ES256 passkeys are supported (most phones and security keys make these)")
    x, y = key.get(-2), key.get(-3)
    if not (isinstance(x, bytes) and isinstance(y, bytes) and len(x) == len(y) == 32):
        raise PasskeyError("bad public key")
    try:
        ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()).public_key()
    except ValueError:
        raise PasskeyError("bad public key")
    return cred_id, x, y, count


def verify_assertion(x: bytes, y: bytes, rp_id: str, auth_b64: str, client_raw: bytes, sig_b64: str, old_count: int) -> int:
    """Check an assertion against a stored key; returns the new sign count."""
    ad = unb64u(auth_b64)
    _, count = auth_data(ad, rp_id)
    key = ec.EllipticCurvePublicNumbers(int.from_bytes(x, "big"), int.from_bytes(y, "big"), ec.SECP256R1()).public_key()
    try:
        key.verify(unb64u(sig_b64), ad + hashlib.sha256(client_raw).digest(), ec.ECDSA(hashes.SHA256()))
    except InvalidSignature:
        raise PasskeyError("signature did not verify")
    if (count or old_count) and count <= old_count:
        raise PasskeyError("this passkey looks cloned (its counter went backwards)")
    return count


def new_challenge() -> str:
    return b64u(os.urandom(32))
