"""The HaiveMind agent skill: one text (AGENTS.md here), installed where each agent looks for skills."""
import os
from pathlib import Path

BODY = Path(__file__).with_name("AGENTS.md")
MARK = "<!-- Written by `haivemind connect`, which replaces this file on its next run. -->"
DESCRIPTION = "Use when recalling prior work or saving facts to HaiveMind."  # Hermes caps descriptions at 60
# agent -> (env var that moves its home, default home, skill dir under it). Each one is documented by its agent.
HOMES = {
    "hermes": ("HERMES_HOME", "~/.hermes", "skills"),
    "claude": ("CLAUDE_CONFIG_DIR", "~/.claude", "skills"),
    "omp": ("PI_CODING_AGENT_DIR", "~/.omp/agent", "skills"),
    "codex": ("CODEX_HOME", "~/.codex", "skills"),
}


def render(agent):
    """SKILL.md (frontmatter: name, description) for skill agents; the plain AGENTS.md snippet for anything else."""
    body = BODY.read_text().rstrip() + "\n\n" + MARK + "\n"
    return body if agent not in HOMES else f"---\nname: haivemind\ndescription: {DESCRIPTION}\n---\n{body}"


def path(agent):
    env, default, sub = HOMES[agent]
    return Path(os.environ.get(env) or default).expanduser() / sub / "haivemind" / "SKILL.md"


def install(agent, force=False):
    """Write the skill. Returns (path, 'installed'|'updated'|'unchanged'). Refuses a file it did not write unless force."""
    p, text = path(agent), render(agent)
    old = p.read_text() if p.exists() else None
    if old == text:
        return p, "unchanged"
    if old is not None and MARK not in old and not force:
        raise FileExistsError(f"{p} exists and was not written by haivemind. Use --force to replace it.")
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text)
    return p, "installed" if old is None else "updated"
