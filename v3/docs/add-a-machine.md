# Add another machine

Each machine gets its own token. Never share one token between two machines.

## Put TLS in front

Keep the server on loopback. Put TLS in front of it, for example with Tailscale:

```sh
tailscale serve --bg --https=443 http://127.0.0.1:8900
```

You should see the address your other machines can reach, for example `https://box.example.ts.net`.

If a proxy or container reaches the server under another host name, add that name to `allowed_hosts` in `config.toml`. Requests with another Host header get 421.

```toml
allowed_hosts = ["box.example.ts.net", "box.example.ts.net:*"]
```

Restart the server after you change the file.

## Connect a client

Run one of these on the server for each machine. Replace `laptop` with a name you will recognise.

```sh
haivemind connect claude laptop
haivemind connect hermes laptop
haivemind connect omp laptop
haivemind connect codex laptop
haivemind connect json laptop
```

You should see the client setup for that machine, with a token shown once. The printed URL is `http://127.0.0.1:8900/mcp`, which only works on the server itself. On the other machine, replace it with your tailnet address, for example `https://box.example.ts.net/mcp`, then paste the setup into that machine's client.

`connect` also installs a short HaiveMind skill (when to search, what to store, how sharing and handoffs work) where that agent loads skills, and prints the path: `~/.hermes/skills/haivemind/`, `~/.claude/skills/haivemind/`, `~/.omp/agent/skills/haivemind/` or `~/.codex/skills/haivemind/` (`HERMES_HOME`, `CLAUDE_CONFIG_DIR`, `PI_CODING_AGENT_DIR` and `CODEX_HOME` move them). Running it again is safe. It never replaces a file it did not write unless you pass `--force`; `--no-skill` skips it. For other clients, `connect json` points you at the same text as a plain `AGENTS.md` snippet.

The skill lands on the machine where you run `connect`, which is the server. For a client on another machine, copy the folder or file `connect` printed on its `skill ...:` line (for example `~/.claude/skills/haivemind/`) to the same path on that machine. Add `--no-skill` if you do not want it written on the server.

## Check it works

```sh
haivemind token list
```

You should see `laptop` with a "last used" time that is fresh after the agent's first call.

## Remove a machine

```sh
haivemind token revoke laptop
```

You should see `revoked 1 token(s) for laptop`. The next call from that machine gets 401.
