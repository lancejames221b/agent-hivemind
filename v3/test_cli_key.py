"""One runnable check for the `haivemind key` CLI commands: python -m unittest -v test_cli_key.
Everything runs against a scratch HAIVEMIND_HOME and HAIVEMIND_KEY_DIR -- never the real ones."""
import contextlib, io, os, shutil, tempfile, unittest
from unittest.mock import patch

from haivemind import cli, sign


class KeyCommand(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp(prefix="hvm-cli-key-home-")
        self.keydir = tempfile.mkdtemp(prefix="hvm-cli-key-keys-")
        self._env = dict(os.environ)
        os.environ["HAIVEMIND_HOME"] = self.home
        os.environ["HAIVEMIND_KEY_DIR"] = self.keydir
        self.run_ok("init", "--machine", "test-device")

    def tearDown(self):
        os.environ.clear(); os.environ.update(self._env)
        shutil.rmtree(self.home, ignore_errors=True)
        shutil.rmtree(self.keydir, ignore_errors=True)

    def run_(self, *argv, person=True):
        out = io.StringIO()
        ctx = patch.object(cli, "person", lambda: None) if person else contextlib.nullcontext()
        with ctx, contextlib.redirect_stdout(out), self.assertRaises(SystemExit) as cm:
            cli.main(list(argv))
        return out.getvalue(), cm.exception.code

    def run_ok(self, *argv, person=True):
        out = io.StringIO()
        ctx = patch.object(cli, "person", lambda: None) if person else contextlib.nullcontext()
        with ctx, contextlib.redirect_stdout(out):
            cli.main(list(argv))
        return out.getvalue()

    def test_generate_then_list_is_empty_until_registered(self):
        out = self.run_ok("key", "generate", "--machine", "phoenix")
        self.assertIn("Public key:", out)
        self.assertIn("Fingerprint:", out)
        self.assertNotIn("PRIVATE", out.upper())
        self.assertTrue((self._keyfile("phoenix")).exists())
        self.assertEqual(self.run_ok("key", "list"), "")

    def test_generate_refuses_to_overwrite_without_force(self):
        self.run_ok("key", "generate", "--machine", "phoenix")
        out, code = self.run_("key", "generate", "--machine", "phoenix", person=False)
        self.assertNotEqual(code, 0)
        self.run_ok("key", "generate", "--machine", "phoenix", "--force")  # --force is fine

    def test_register_requires_a_person_at_a_terminal(self):
        pub = self._pub("phoenix")
        out, code = self.run_("key", "register", "phoenix", pub, person=False)
        self.assertNotEqual(code, 0)
        self.assertIn("person at a terminal", out + str(code))

    def test_register_then_list_shows_it_active(self):
        pub = self._pub("phoenix")
        self.run_ok("key", "register", "phoenix", pub)
        out = self.run_ok("key", "list")
        self.assertIn("phoenix", out)
        self.assertIn(sign.fingerprint(pub), out)
        self.assertIn("active", out)
        self.assertNotIn(pub, out)  # the full public key isn't dumped in the listing, only its fingerprint

    def test_revoke_then_list_shows_it_revoked(self):
        pub = self._pub("phoenix")
        self.run_ok("key", "register", "phoenix", pub)
        self.run_ok("key", "revoke", "phoenix")
        self.assertIn("revoked", self.run_ok("key", "list"))

    def test_register_rejects_a_second_active_key_for_the_same_machine(self):
        self.run_ok("key", "register", "phoenix", self._pub("phoenix"))
        out, code = self.run_("key", "register", "phoenix", "a-different-fake-pubkey", person=False)
        self.assertNotEqual(code, 0)

    def _keyfile(self, machine):
        from pathlib import Path
        return Path(self.keydir) / f"{machine}.ed25519"

    def _pub(self, machine):
        _, pub = sign.generate_device_key(machine, key_dir=self.keydir, force=True)
        return pub

    def test_init_writes_rooms_default(self):
        from pathlib import Path
        import socket
        text = (Path(self.home) / "config.toml").read_text()
        self.assertIn('listen = "0.0.0.0:8910"', text)
        rooms = text[text.index("[rooms]"):]
        public_url = [ln for ln in rooms.splitlines() if ln.startswith("public_url")][0]
        self.assertNotIn("127.0.0.1", public_url)
        os.environ.pop("HAIVEMIND_ROOMS_HOSTS", None)
        cli.config()
        hosts = os.environ["HAIVEMIND_ROOMS_HOSTS"]
        self.assertIn(socket.gethostname().lower(), hosts)

    def test_init_writes_rooms_default_mixed_case_hostname(self):
        from pathlib import Path
        new_home = tempfile.mkdtemp(prefix="hvm-cli-key-home2-")
        self.addCleanup(lambda: shutil.rmtree(new_home, ignore_errors=True))
        old_home = os.environ["HAIVEMIND_HOME"]
        try:
            os.environ["HAIVEMIND_HOME"] = new_home
            with patch.object(cli.socket, "gethostname", return_value="MyBox"):
                self.run_ok("init", "--machine", "test-device")
            text = (Path(new_home) / "config.toml").read_text()
            public_url = [ln for ln in text[text.index("[rooms]"):].splitlines() if ln.startswith("public_url")][0]
            self.assertIn("http://mybox:8910", public_url)
        finally:
            os.environ["HAIVEMIND_HOME"] = old_home

    def test_room_create_cli_different_owner_and_archived(self):
        rooms_dir = tempfile.mkdtemp(prefix="hvm-cli-rooms-")
        self.addCleanup(lambda: shutil.rmtree(rooms_dir, ignore_errors=True))
        os.environ["HAIVEMIND_ROOMS_DIR"] = rooms_dir
        out = self.run_ok("room", "create", "proj", "--owner", "alice")
        self.assertIn("room proj created, owner alice", out)
        _, code = self.run_("room", "create", "proj", "--owner", "mallory")
        self.assertNotEqual(code, 0)
        self.run_ok("room", "archive", "proj")
        _, code = self.run_("room", "create", "proj", "--owner", "alice")
        self.assertNotEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
