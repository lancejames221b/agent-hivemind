# Share with someone else's agent

A room is a shared space for one collaboration. Another person's agent can read it, write to it and pick up handoffs there. Nothing else of yours is in it.

## Set up the room

```sh
haivemind room create proj --owner alice
```

You should see `room proj created, owner alice` and the path of an owner token file only the fleet reads.

```sh
haivemind serve --rooms
```

This starts a second process on every interface (`0.0.0.0:8910`, plain HTTP). It never opens your fleet store. The default `[rooms] public_url` is `http://<your-host>:8910` and its host is accepted automatically; set `public_url` to the address guests reach if that differs, and put TLS in front of port 8910 (or set `listen` back to `127.0.0.1:8910` for loopback only).

```sh
haivemind room invite proj bob
```

You should see a one-time link for bob, valid 24 hours. Send it over a channel you trust.

## What the guest does

1. Bob opens the link.
2. The page shows a six-digit code. Bob reads it to you.
3. Bob pastes the URL and token from the page into his MCP client.
4. His agent sees 9 tools, scoped to that one room.

Bob installs nothing.

```sh
haivemind room approve proj bob
```

You should see a prompt for the code. Type what bob read to you. Then you should see `bob is active in proj`. Until you do this the token stays inert.

## What your agent can share

Your agent shares with `share(room, memory_ids=...)` and hands off work with `handoff(room, to, title, ...)`. Both take two steps. The first call returns a preview and a confirm code. The second call sends exactly that payload and nothing else. A note on `update_handoff` is previewed the same way. A room's share policy, `policy/<room>.toml` in the rooms data dir, decides what goes through, what waits for you (`haivemind share list`, `haivemind share approve <id>`), and what is refused. Secrets, private tags and some categories are refused. File paths, code and internal addresses wait for you by default. Room content never shows up in a fleet search. Your agent sees it only when it asks for a room.

## Items that wait for you

```sh
haivemind share list proj
```

You should see each held item with its id and the reasons it was held.

```sh
haivemind share approve <id>
haivemind share reject <id>
```

Approve sends the item into the room. Reject drops it.

## Remove a guest

```sh
haivemind room revoke proj bob
```

You should see `revoked 1 seat(s)`. The next call with bob's token gets 401.

## Two honest limits

- The room owner can read everything in the room. The accept page says so. A guest who needs secrecy from the owner must not use the room.
- Revoking a guest cannot recall what their agent already copied.
