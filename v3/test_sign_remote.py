"""One runnable check for the client-side signing helpers against a REAL fleet server on loopback:
python -m unittest -v test_sign_remote. Run on its own, like test_fleet.py (one FastMCP app per process)."""
import socket, tempfile, threading, time, unittest

import uvicorn  # noqa: E402
from haivemind import fleet, sign  # noqa: E402


def start(asgi):
    s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
    srv = uvicorn.Server(uvicorn.Config(asgi, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=srv.run, daemon=True)
    t.start()
    while not srv.started:
        assert t.is_alive(), "server failed to start"
        time.sleep(0.05)
    return f"http://127.0.0.1:{port}"


class RemoteSigningHelpers(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="hvm-sign-remote-")
        cls.keydir = tempfile.mkdtemp(prefix="hvm-sign-remote-keys-")
        cls.S = fleet.Store(cls.tmp + "/fleet", vectors=False)
        cls.tok = cls.S.token_add("phoenix")
        cls.url = start(fleet.app(cls.S, fleet.RoomLink(cls.tmp + "/rooms", "http://127.0.0.1:1"), ["127.0.0.1:*"]))
        _, pub = sign.generate_device_key("phoenix", key_dir=cls.keydir)
        cls.S.device_key_add("phoenix", pub)

    def test_store_signed_memory_round_trips_over_real_http(self):
        mid = sign.store_signed_memory(self.url, self.tok, "phoenix", "built over real MCP", "global",
                                        key_dir=self.keydir)
        m = self.S.get(mid)
        self.assertEqual((m["content"], m["signature_status"], m["device"]), ("built over real MCP", "verified", "phoenix"))

    def test_update_signed_memory_preserves_untouched_fields_and_reverifies(self):
        mid = sign.store_signed_memory(self.url, self.tok, "phoenix", "v1", "project", tags=["a", "b"], key_dir=self.keydir)
        sign.update_signed_memory(self.url, self.tok, "phoenix", mid, content="v2", key_dir=self.keydir)
        m = self.S.get(mid)
        self.assertEqual((m["content"], m["category"], m["tags"], m["signature_status"]), ("v2", "project", ["a", "b"], "verified"))

    def test_forged_signature_over_http_is_rejected(self):
        import uuid
        mid = uuid.uuid4().hex
        result = sign._mcp_call(self.url, self.tok, "store_memory", content="forged", category="global", tags=[],
                                mid=mid, sig="bm90LWEtcmVhbC1zaWc=", signed_at=time.time())
        self.assertTrue(isinstance(result, str) and result.startswith("Error"), result)
        self.assertIsNone(self.S.get(mid))

    def test_wrapper_raises_runtimeerror_for_a_server_side_rejection(self):
        import uuid
        mid = uuid.uuid4().hex
        other_keydir = tempfile.mkdtemp(prefix="hvm-sign-remote-otherkey-")
        sign.generate_device_key("phoenix", key_dir=other_keydir, force=True)  # a key the server never registered
        with self.assertRaises(RuntimeError):
            sign.store_signed_memory(self.url, self.tok, "phoenix", "forged via helper", "global", key_dir=other_keydir)
        self.assertEqual(self.S.search("forged via helper", semantic=False)["memories"], [])


if __name__ == "__main__":
    unittest.main()
