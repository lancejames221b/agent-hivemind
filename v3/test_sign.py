"""One runnable check for device-signed memories: python -m unittest -v test_sign."""
import tempfile, time, unittest, uuid
from io import StringIO
from pathlib import Path

from haivemind import fleet, sign


class DeviceSigning(unittest.TestCase):
    def setUp(self):
        self.s = fleet.Store(tempfile.mkdtemp(prefix="hvm-sign-test-"), vectors=False)
        self.keydir = Path(tempfile.mkdtemp(prefix="hvm-sign-keys-"))
        _, pub = sign.generate_device_key("generic", key_dir=self.keydir)
        self.priv = sign.load_device_private_key("generic", key_dir=self.keydir)
        self.s.device_key_add("generic", pub)

    def test_signed_write_verifies(self):
        mid = self.s.add("deploy finished", "global", machine="generic", sign_with=self.priv)
        m = self.s.get(mid)
        self.assertEqual(m["signature_status"], "verified")
        self.assertEqual(m["device"], "generic")

    def test_tamper_detected(self):
        mid = self.s.add("deploy finished", "global", machine="generic", sign_with=self.priv)
        self.s.db.execute("update memories set content=? where id=?", ("deploy FAILED", mid))
        m = self.s.get(mid)
        self.assertEqual(m["signature_status"], "bad-signature")

    def test_unsigned_legacy_memory_still_reads(self):
        mid = self.s.add("old note, no signature", "global", machine="generic")
        m = self.s.get(mid)
        self.assertEqual(m["signature_status"], "unsigned")
        self.assertEqual(m["content"], "old note, no signature")

    def test_unknown_device_key(self):
        other_keydir = Path(tempfile.mkdtemp(prefix="hvm-sign-keys-other-"))
        _, _ = sign.generate_device_key("max", key_dir=other_keydir)
        priv_max = sign.load_device_private_key("max", key_dir=other_keydir)
        mid = self.s.add("note from an unregistered device", "global", machine="max", sign_with=priv_max)
        m = self.s.get(mid)
        self.assertEqual(m["signature_status"], "unverified (no key on file for device)")

    def test_revoked_key(self):
        mid = self.s.add("deploy finished", "global", machine="generic", sign_with=self.priv)
        self.s.device_key_revoke("generic")
        m = self.s.get(mid)
        self.assertEqual(m["signature_status"], "unverified (key revoked)")

    def test_device_key_add_validates_machine_name(self):
        with self.assertRaises(ValueError):
            self.s.device_key_add("bad name!", "whatever")

    def test_device_key_add_rejects_duplicate_active(self):
        with self.assertRaises(ValueError):
            self.s.device_key_add("generic", "anotherkey")

    def test_device_key_add_allows_rotate_after_revoke(self):
        self.s.device_key_revoke("generic")
        _, pub2 = sign.generate_device_key("generic", key_dir=self.keydir, force=True)
        self.s.device_key_add("generic", pub2)
        self.assertEqual([k["revoked"] is None for k in self.s.device_keys() if k["machine"] == "generic"], [True])

    def test_edit_then_resign_verifies_and_keeps_history(self):
        mid = self.s.add("deploy finished", "global", machine="generic", sign_with=self.priv)
        first_sig = self.s.get(mid)["metadata"]["sig"]
        self.s.update(mid, content="deploy finished, rolled back", machine="generic", sign_with=self.priv)
        m = self.s.get(mid)
        self.assertEqual(m["signature_status"], "verified")
        self.assertEqual(m["content"], "deploy finished, rolled back")
        self.assertEqual(m["metadata"]["history"][0]["sig"], first_sig)
        self.assertNotEqual(m["metadata"]["sig"], first_sig)

    def test_edit_by_different_device_records_new_signer(self):
        max_keydir = Path(tempfile.mkdtemp(prefix="hvm-sign-keys-max-"))
        _, pub_max = sign.generate_device_key("max", key_dir=max_keydir)
        priv_max = sign.load_device_private_key("max", key_dir=max_keydir)
        self.s.device_key_add("max", pub_max)

        mid = self.s.add("deploy finished", "global", machine="generic", sign_with=self.priv)
        self.s.update(mid, content="deploy finished, verified by max", machine="max", sign_with=priv_max)
        m = self.s.get(mid)
        self.assertEqual(m["signature_status"], "verified")
        self.assertEqual(m["device"], "max")
        self.assertEqual(m["metadata"]["history"][0]["device"], "generic")

    def test_edit_without_resign_shows_bad_signature(self):
        mid = self.s.add("deploy finished", "global", machine="generic", sign_with=self.priv)
        self.s.update(mid, content="deploy finished, edited without resigning", machine="generic")
        m = self.s.get(mid)
        self.assertEqual(m["signature_status"], "bad-signature")


class RemoteSignature(unittest.TestCase):
    """Covers the path a networked MCP client uses: it signs locally with its own key and sends
    only (mid, sig, signed_at) -- the server never sees or needs the private key."""

    def setUp(self):
        self.s = fleet.Store(tempfile.mkdtemp(prefix="hvm-remote-sign-test-"), vectors=False)
        self.keydir = Path(tempfile.mkdtemp(prefix="hvm-remote-sign-keys-"))
        _, pub = sign.generate_device_key("phoenix", key_dir=self.keydir)
        self.priv = sign.load_device_private_key("phoenix", key_dir=self.keydir)
        self.s.device_key_add("phoenix", pub)

    def _client_signs(self, mid, category, tags, content, machine, signed_at):
        return sign.sign_memory(self.priv, mid, category, tags, content, machine, signed_at)

    def test_client_signed_add_verifies(self):
        mid, signed_at = uuid.uuid4().hex, time.time()
        sig = self._client_signs(mid, "global", [], "signed over MCP", "phoenix", signed_at)
        got = self.s.add("signed over MCP", "global", machine="phoenix", mid=mid,
                          remote_signature={"sig": sig, "signed_at": signed_at})
        self.assertEqual(got, mid)
        self.assertEqual(self.s.get(mid)["signature_status"], "verified")

    def test_client_signed_update_verifies_and_keeps_history(self):
        mid, signed_at = uuid.uuid4().hex, time.time()
        sig = self._client_signs(mid, "global", [], "v1", "phoenix", signed_at)
        self.s.add("v1", "global", machine="phoenix", mid=mid, remote_signature={"sig": sig, "signed_at": signed_at})
        signed_at2 = time.time()
        sig2 = self._client_signs(mid, "global", [], "v2", "phoenix", signed_at2)
        self.s.update(mid, content="v2", machine="phoenix", remote_signature={"sig": sig2, "signed_at": signed_at2})
        m = self.s.get(mid)
        self.assertEqual((m["content"], m["signature_status"]), ("v2", "verified"))
        self.assertEqual(m["metadata"]["history"][0]["sig"], sig)

    def test_bogus_signature_is_rejected_not_stored(self):
        mid, signed_at = uuid.uuid4().hex, time.time()
        with self.assertRaises(ValueError):
            self.s.add("forged", "global", machine="phoenix", mid=mid,
                       remote_signature={"sig": "not-a-real-signature", "signed_at": signed_at})
        self.assertIsNone(self.s.get(mid))

    def test_cannot_claim_a_device_it_has_no_key_for(self):
        mid, signed_at = uuid.uuid4().hex, time.time()
        sig = self._client_signs(mid, "global", [], "claiming to be max", "phoenix", signed_at)
        with self.assertRaises(ValueError):
            self.s.add("claiming to be max", "global", machine="max", mid=mid,  # signed as phoenix, authenticated as max
                       remote_signature={"sig": sig, "signed_at": signed_at})

    def test_sign_with_and_remote_signature_are_mutually_exclusive(self):
        with self.assertRaises(ValueError):
            self.s.add("x", "global", machine="phoenix", sign_with=self.priv, remote_signature={"sig": "x", "signed_at": 1})


class DeviceKeyExportImport(unittest.TestCase):
    def test_export_import_keys_round_trips_without_private_material(self):
        s1 = fleet.Store(tempfile.mkdtemp(prefix="hvm-keyexport-a-"), vectors=False)
        keydir = Path(tempfile.mkdtemp(prefix="hvm-keyexport-keys-"))
        _, pub = sign.generate_device_key("jen", key_dir=keydir)
        s1.device_key_add("jen", pub)
        s1.device_key_revoke("jen")  # exercise the revoke history, not just a bare add

        buf = StringIO()
        n = s1.export_device_keys(buf)
        self.assertEqual(n, 1)
        dumped = buf.getvalue()
        priv_raw = (keydir / "jen.ed25519").read_bytes()
        self.assertNotIn(priv_raw, dumped.encode())  # only ever the public half

        s2 = fleet.Store(tempfile.mkdtemp(prefix="hvm-keyexport-b-"), vectors=False)
        imported = s2.import_device_keys(dumped.splitlines())
        self.assertEqual(imported, 1)
        keys = {k["machine"]: k for k in s2.device_keys()}
        self.assertEqual(keys["jen"]["pubkey"], pub)
        self.assertIsNotNone(keys["jen"]["revoked"])  # revoke history travelled too


class ConsoleSigning(unittest.TestCase):
    """console.py signs edits with its own local key, named machine "console", when one is on file;
    otherwise it falls back to unsigned exactly as before this feature. No live console/server here --
    just the same load-key-or-None behavior console._console_signing_key relies on."""

    def test_no_console_key_on_file_means_unsigned_edit(self):
        s = fleet.Store(tempfile.mkdtemp(prefix="hvm-console-sign-test-"), vectors=False)
        keydir = Path(tempfile.mkdtemp(prefix="hvm-console-sign-keys-empty-"))
        key = None
        try:
            key = sign.load_device_private_key("console", key_dir=keydir)
        except FileNotFoundError:
            pass
        self.assertIsNone(key)
        mid = s.add("console note", "global", machine="console", sign_with=key)
        self.assertEqual(s.get(mid)["signature_status"], "unsigned")

    def test_console_key_on_file_signs_the_edit(self):
        s = fleet.Store(tempfile.mkdtemp(prefix="hvm-console-sign-test2-"), vectors=False)
        keydir = Path(tempfile.mkdtemp(prefix="hvm-console-sign-keys-"))
        _, pub = sign.generate_device_key("console", key_dir=keydir)
        priv = sign.load_device_private_key("console", key_dir=keydir)
        s.device_key_add("console", pub)
        mid = s.add("console note v1", "global", machine="console", sign_with=priv)
        s.update(mid, content="console note v2", machine="console", sign_with=priv)
        self.assertEqual(s.get(mid)["signature_status"], "verified")


if __name__ == "__main__":
    unittest.main()
