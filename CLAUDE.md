# CLAUDE.md: HaiveMind (live on generic = 3.0, code in v3/)

The root `src/` tree and the old 57-tool surface are **2.x**, stopped and kept for reference (old guide: `docs/CLAUDE-2x.md`). Live service runs `v3/`. Do not start 2.x (`haivemind-2x`, `memory-remote-mcp`).

## Live layout (generic)
- Fleet: `127.0.0.1:8900/mcp` (user unit `haivemind.service`), data `~/.local/share/haivemind`, vault `~/.haivemind/vault`
- Rooms: `127.0.0.1:8910/mcp` (system unit `haivemind-rooms.service`), data `~/.local/share/haivemind-rooms`
- Tailnet: `https://generic.fin-snares.ts.net` (fleet), `:10443` (rooms). Console: `/console`
- Auth: per-machine bearer token. Clients send `Authorization: Bearer $HAIVEMIND_API_TOKEN`. Tokens are minted/revoked by the owner at a terminal (`haivemind token add|list|revoke`); never print or paste them.
- Services run the v3 working tree: run the v3 tests before restarting.

## MCP tools (fleet: 14, nothing else exists)
`store_memory`, `search_memories`, `retrieve_memory`, `update_memory`, `delete_memory` (soft), `get_recent_memories`, `get_memory_stats`, `list_vault_contents`, `push_vault_file`, `pull_vault_file`, `inbox`, `share`, `handoff`, `update_handoff`.
- Any category string works. Category `security` is hidden from default search/recent: pass `category="security"`.
- `share` and `handoff` are two-step (preview, then confirm code). Room members, invites, approvals and held shares are owner-only, at a terminal or the console. Agents never do them.
- Removed from 2.x (do not call): agent roster/delegate/broadcast, kanban, projects, incidents, runbooks, config snapshots, log/DR tools, teams, vaults with secrets, modes, GDPR and bulk delete.

## Commands (v3/, venv `v3/.venv`)
- `haivemind status | doctor | audit verify | console`
- Tests, one file per process: `python -m unittest test_rooms`, `test_fleet`, `test_skills`, `test_console`, `test_migrate`
- Backup: `~/.hermes/scripts/haivemind_backup.sh` (daily 03:30; `--pin` before any change). Newest result: `/media/generic/storage1/backups/haivemind/v3/LAST_RESULT.txt`
- Cheat sheet: vault `docs/haivemind-cheatsheet.md`. Living plan: `v3/Continue.md`, frozen asks: `v3/REQ.md`

## Rules
- Never `docker restart metamcp`. Never git push without the owner's go and PIN.
- Diagnosis hints: 401 = missing/revoked token; 421 = host not in `allowed_hosts`.
- 2.x data under `~/dev/haivemind/haivemind-mcp-server/data` and the 2026-12-06 storage1 backup are never modified.

## Standing owner instructions (carried over verbatim from the 2.x guide)
- if you get an mcp failure for haivemind, we need to stop and fix it.
- also for each ticket can you add haivemind awareness so it can learn across the system when necessary fro this project:
- then also put these in sequence with storyname -> ticket, and maybe order they should be done in. if they can be done in parallel add 1a, 1b to them or some kind of lettering .
- all these tickets that can be done in parallel, do in parallel then update tickets when done. put in progress when doing.
- when using xargs kill try not to kill claude code session
