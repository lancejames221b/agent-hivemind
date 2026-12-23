# HaiveMind

HaiveMind is private, self-hosted memory for your AI agents, shared across your own machines over MCP.
It also hosts rooms: a room is a shared space for one collaboration, where another person's agent can read, write and pick up handoffs. Nothing else of yours is in it.
It is one Python package and one SQLite file per process. It has no cloud service and no telemetry.

## Guides

- [Get started in 5 minutes](https://github.com/lancejames221b/haivemind/blob/main/docs/getting-started.md)
- [Add another machine](https://github.com/lancejames221b/haivemind/blob/main/docs/add-a-machine.md)
- [Share with someone else's agent](https://github.com/lancejames221b/haivemind/blob/main/docs/share-with-someone.md)
- [Run HaiveMind as a service](https://github.com/lancejames221b/haivemind/blob/main/docs/run-as-a-service.md)
- [When something is off](https://github.com/lancejames221b/haivemind/blob/main/docs/troubleshooting.md)

## Quickstart

Requires Python 3.11 or later.

```sh
pipx install haivemind            # or: uv tool install haivemind
pipx ensurepath   # or: uv tool update-shell
# open a new terminal so `haivemind` is on PATH
haivemind init                    # data dir (mode 700), config, first machine token (shown once)
haivemind serve                   # fleet server on 127.0.0.1:8900
```

Rerunning `init` changes nothing. `haivemind doctor` checks dependencies, listen addresses and data dir permissions.

Hybrid search (keywords plus vectors) needs the optional extra: `pipx install 'haivemind[vectors]'`. It pulls in chromadb and its large dependency tree. Without it, search uses SQLite FTS5, which handles exact tokens and keywords well.

## Connect an agent

`init` prints a ready Claude Code command for the first machine. On every other machine, pair it:

```sh
haivemind join https://box.example.ts.net   # on the new machine: makes its signing key, shows a pairing code, waits
haivemind approve ABCD-EFGH                 # on the server, or with your passkey on the console's Home page
```

The token goes straight to the new machine and is never shown. From a checkout, `sh install.sh https://box.example.ts.net` installs HaiveMind and then runs `join`. Details: [Add another machine](https://github.com/lancejames221b/haivemind/blob/main/docs/add-a-machine.md).

To do it by hand instead, mint a token and paste it yourself:

```sh
haivemind connect claude laptop   # claude mcp add --transport http haivemind ... --header "Authorization: Bearer hvm_f_..."
haivemind connect hermes laptop   # mcp_servers block for ~/.hermes/config.yaml
haivemind connect omp laptop      # {"mcpServers": {...}} for ~/.omp/agent/mcp.json
haivemind connect codex laptop    # codex mcp add ... --bearer-token-env-var HAIVEMIND_TOKEN
haivemind connect json laptop     # generic {"mcpServers": {...}} for any MCP client
haivemind token list | revoke <machine>
```

`connect` also installs a short agent skill. Details: [Add another machine](https://github.com/lancejames221b/haivemind/blob/main/docs/add-a-machine.md).

The agent gets 14 tools: `store_memory`, `search_memories`, `retrieve_memory`, `update_memory`, `delete_memory` (soft by default), `get_recent_memories`, `get_memory_stats`, `list_vault_contents`, `push_vault_file`, `pull_vault_file`, `inbox`, `share`, `handoff`, `update_handoff`. Any category string is accepted and kept as given. Category `security` is left out of default search and recent lists; ask for it with `category="security"`.

To reach the server from other machines, keep it on loopback and put TLS in front, for example `tailscale serve`. If a proxy or container reaches it under another host name, add that name to `allowed_hosts` in `config.toml`.

## Rooms and sharing

```sh
haivemind room create proj --owner alice   # owner token goes to a 0600 file only the fleet reads
haivemind serve --rooms                    # second process on every interface (0.0.0.0:8910, plain HTTP); it never opens the fleet store
haivemind room invite proj bob             # one-time link, valid 24h. Send it over a channel you trust
haivemind room approve proj bob            # after bob reads you the six-digit code from the accept page
haivemind room revoke proj bob             # the next call with bob's token gets 401
```

The default `[rooms] public_url` is `http://<your-host>:8910` and its host is accepted automatically; set `public_url` to the address guests reach if that differs, and put TLS in front of port 8910 (or set `listen` back to `127.0.0.1:8910` for loopback only). Bob installs nothing. He gets a URL and a token for his MCP client, and his agent sees 9 tools scoped to that one room.

Sharing takes two steps, a preview and a confirm, and the room's share policy decides what goes through, what waits for you and what is refused. A note on `update_handoff` is previewed the same way. Walkthrough: [Share with someone else's agent](https://github.com/lancejames221b/haivemind/blob/main/docs/share-with-someone.md).

## Owner console

The console needs a login: every page answers 401 until you open a one-time link. `haivemind console` prints a one-time login link (5 minutes, single use) to `/console` on the fleet server: Home, Memories (search, edit, delete), Rooms (invite, approve by check code, renew, revoke, held shares), Audit (a plain history of who did what), Help, Settings (machine tokens, room policy). It answers loopback clients only, plus requests Tailscale Serve forwards from the logins in `console_tailscale_users` (Funnel traffic is always refused), unless `console_remote = true`; MCP tokens do not open it and its cookie does not open `/mcp`. Every change it makes is in the audit chain with actor `console`.

Set `owner = "Your name"` in `config.toml` to show your name in the header; restart the server after you change the file.

## Other commands

`haivemind status`, `haivemind doctor`, `haivemind audit verify`, `haivemind audit tail [--rooms]`, `haivemind export [file]`, `haivemind import <file>`, `haivemind reindex`. Commands that grant or remove access refuse to run without a terminal. `haivemind-rooms` is kept as an alias for the rooms-only command set, where `serve` starts the rooms server.

## Security model

- **Tokens.** Each machine gets its own token (`hvm_f_`). Each room member gets a token for one room (`hvm_r_`). Only SHA-256 hashes are stored, and a token is shown once. A room token gets 401 on the fleet endpoint. After 10 failed attempts in a minute from one address, further failures from it get 429 and are not logged; a valid token keeps working. Each room guest is limited to 120 requests a minute.
- **Pairing.** `/pair/request` and `/pair/collect` need no token, so anyone who can reach the server can ask to join; nothing happens until you approve. Every request is signed by the new machine's own key, for this server's name. A code works once, for 10 minutes; requests, waiting machines and wrong codes are capped; browsers and Tailscale Funnel are refused. Only the key that was approved can collect the token. A name that already has a token, or another or revoked key, is never replaced. The console needs a fresh passkey touch per machine, not just a session. `pairing = false` in `config.toml` turns it off.
- **No MCP tool can grant access.** Create, invite, approve, renew and revoke exist only in the CLI and the owner console, and the CLI refuses to run them without a terminal. That stops an agent that reaches HaiveMind over MCP. It does not stop an agent that has a shell as your OS user: it can open a pseudo-terminal or the database files. If your agents run shell commands as you, read the dedicated-account layout in SECURITY.md. An invite link works once and stays inert until you confirm the check code with the real person.
- **Two processes, two data dirs.** The rooms process has no code path to fleet data. Share and handoff copy content, category and tags. Machine and metadata stay in the fleet.
- **Room content is untrusted.** Every room response is labelled. If your side read someone else's room content in the last 30 minutes, its writes into that room wait for you.
- **Audit.** Writes, shares, token changes and auth failures go to a hash-chained log. Rooms also log reads. The log holds ids and counts, never content. `haivemind audit verify` checks the chain. The chain shows edits and removals inside the log. It cannot show a cut-off tail or a full rewrite by someone with file access, so keep the head that `haivemind audit verify` prints somewhere else if that matters to you.
- **Encryption: none at the application level.** Memories are plaintext in SQLite. Protection comes from data dir mode 700 plus full-disk encryption, and `haivemind doctor` warns when it cannot confirm the latter. TLS is your proxy's job. `export` writes plaintext, so pipe it through `age` or `gpg`.
- **The room owner can read everything in the room.** The accept page says so. A guest who needs secrecy from the owner must not use the room. Revoking a guest cannot recall what their agent already copied.

## Run it as a service

Unit files for systemd and launchd: [Run it as a service](https://github.com/lancejames221b/haivemind/blob/main/docs/run-as-a-service.md) and `contrib/systemd/`.

## Files

The fleet keeps everything in `~/.local/share/haivemind`: `config.toml`, `fleet.db`, `vault/`. Override the location with `HAIVEMIND_HOME`. Rooms live in `~/.local/share/haivemind-rooms`: `rooms.db`, `policy/`, `owner-tokens/`.
`haivemind doctor` fails when a data dir or the vault dir is readable by other users.

To back up, stop both servers and copy both directories. Restoring them on a new machine brings back memories, vault, machine tokens, rooms, guest seats and both audit chains; keep the same `public_url` so guests' tokens keep working. `haivemind export` writes memories only (no vault, tokens or rooms), for moving them into another fleet with `haivemind import`.

## Develop

```sh
git clone https://github.com/lancejames221b/haivemind && cd haivemind
python -m venv .venv && . .venv/bin/activate && pip install -e .
python -m unittest -v test_rooms     # run each file on its own: FastMCP serves one app per process
python -m unittest -v test_fleet
python -m unittest -v test_skills
python -m unittest -v test_console
python -m unittest -v test_join
python -m unittest -v test_migrate   # needs the [vectors] extra
```

Report security issues as described in [SECURITY.md](SECURITY.md). Licensed under Apache-2.0.
