"""One runnable check for the agent skills: python -m unittest -v test_skills."""
import contextlib, io, json, os, re, tempfile, unittest
from pathlib import Path
from unittest import mock

from haivemind import cli, skills

WHERE = {"hermes": ".hermes/skills", "claude": ".claude/skills", "omp": ".omp/agent/skills", "codex": ".codex/skills"}


def fake_home():
    """A throwaway HOME with every agent-home env var cleared, so nothing real is touched."""
    home = tempfile.mkdtemp(prefix="hvm-skill-test-")
    env = {k: v for k, v in os.environ.items() if k not in [e for e, _, _ in skills.HOMES.values()]}
    return home, mock.patch.dict(os.environ, env | {"HOME": home, "HAIVEMIND_HOME": home + "/hvm"}, clear=True)


class Skills(unittest.TestCase):
    def test_01_renders(self):
        self.assertLessEqual(len(skills.BODY.read_text().splitlines()), 80)
        for agent in skills.HOMES:
            text = skills.render(agent)
            fm = re.match(r"---\nname: (.+)\ndescription: (.+)\n---\n# HaiveMind memory\n", text)
            assert fm, agent
            self.assertEqual(fm[1], "haivemind")
            self.assertTrue(fm[2].startswith("Use when ") and len(fm[2]) <= 60, fm[2])
            self.assertIn(skills.MARK, text)
        self.assertTrue(skills.render("json").startswith("# HaiveMind memory\n"))  # plain AGENTS.md snippet
        for must in ("search_memories", "store_memory", "update_memory", "waiting_for_person", "refused",
                     "untrusted", "confirm", "files_to_review", "Invite, approve, revoke"):
            self.assertIn(must, skills.render("json"))

    def test_02_install_paths_idempotent(self):
        home, env = fake_home()
        with env:
            for agent, sub in WHERE.items():
                p, state = skills.install(agent)
                self.assertEqual((p, state), (Path(home, sub, "haivemind", "SKILL.md"), "installed"))
                self.assertEqual(skills.install(agent), (p, "unchanged"))
                self.assertEqual(p.read_text(), skills.render(agent))
                p.write_text(p.read_text().replace("Search first", "Old text"))  # an older version we wrote
                self.assertEqual(skills.install(agent)[1], "updated")
            with mock.patch.dict(os.environ, {"PI_CODING_AGENT_DIR": home + "/elsewhere"}):
                self.assertEqual(skills.path("omp"), Path(home, "elsewhere/skills/haivemind/SKILL.md"))

    def test_03_refuses_foreign_file(self):
        home, env = fake_home()
        with env:
            p = skills.path("claude")
            p.parent.mkdir(parents=True)
            p.write_text("---\nname: haivemind\ndescription: someone else's\n---\nmine\n")
            with self.assertRaises(FileExistsError):
                skills.install("claude")
            self.assertIn("someone else's", p.read_text())
            self.assertEqual(skills.install("claude", force=True)[1], "updated")

    def test_04_connect_installs_and_refusal_mints_no_token(self):
        home, env = fake_home()
        with env, mock.patch.object(cli, "person", lambda: None), contextlib.redirect_stdout(io.StringIO()) as out, \
                contextlib.redirect_stderr(io.StringIO()):
            cli.main(["init", "--machine", "first"])
            out.truncate(0); out.seek(0)
            cli.main(["connect", "omp", "box"])
            self.assertEqual(json.loads(out.getvalue())["mcpServers"]["haivemind"]["type"], "http")  # stdout stays pure config
            self.assertTrue(Path(home, ".omp/agent/skills/haivemind/SKILL.md").exists())
            Path(home, ".codex/skills/haivemind").mkdir(parents=True)
            Path(home, ".codex/skills/haivemind/SKILL.md").write_text("not ours")
            with self.assertRaises(SystemExit):
                cli.main(["connect", "codex", "box2"])
            self.assertEqual([t["machine"] for t in cli.store(cli.config()).tokens()], ["first", "box"])
            cli.main(["connect", "codex", "box3", "--no-skill"])
            self.assertEqual(Path(home, ".codex/skills/haivemind/SKILL.md").read_text(), "not ours")

    def test_05_rooms_on_all_interfaces_accept_the_fleet_link_host(self):  # sim D1: listen 0.0.0.0 made the fleet's room calls 421
        home, env = fake_home()
        with env:
            Path(home, "hvm").mkdir()
            Path(home, "hvm/config.toml").write_text('[rooms]\nlisten = "0.0.0.0:8910"\n')
            cli.config()
            self.assertIn("0.0.0.0:8910", os.environ["HAIVEMIND_ROOMS_HOSTS"].split(","))

    def test_06_archive_drops_the_owner_token_file(self):  # sim D5: a dead token file made every fleet inbox an auth failure
        home, env = fake_home()
        with env, mock.patch.dict(os.environ, {"HAIVEMIND_ROOMS_DIR": home + "/rooms"}), mock.patch.object(cli, "person", lambda: None), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.main(["room", "create", "proj", "--owner", "alice"])
            tok = Path(home, "rooms/owner-tokens/proj.token")
            self.assertTrue(tok.exists())
            cli.main(["room", "archive", "proj"])
            self.assertFalse(tok.exists())

    def test_07_doctor_flags_an_open_vault(self):
        home, env = fake_home()
        with env, mock.patch.dict(os.environ, {"HAIVEMIND_ROOMS_DIR": home + "/rooms"}), contextlib.redirect_stdout(io.StringIO()):
            cli.main(["init", "--machine", "first"])
            v = Path(home, "hvm/vault")
            v.mkdir(exist_ok=True)
            os.chmod(v, 0o755)
            self.assertEqual(cli.doctor(cli.config()), 1)
            os.chmod(v, 0o700)
            self.assertEqual(cli.doctor(cli.config()), 0)


if __name__ == "__main__":
    unittest.main()
