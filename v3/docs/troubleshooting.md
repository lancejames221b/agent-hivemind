# When something is off

| Symptom | Cause | Fix |
| --- | --- | --- |
| 401 `{"error": "unauthorized"}` | The token is missing, mistyped or revoked. | `haivemind token list`, then `haivemind connect <client> <machine>` again. |
| 429 `too many failures` | Some client keeps sending a bad token from your address, more than 10 a minute. Clients with a valid token keep working. | Wait a minute and fix the bad client. `haivemind audit tail` shows `auth_fail` lines. |
| 429 `slow down: this room allows a guest 120 requests a minute` | A room guest went over the limit. | Wait a minute. |
| 421 with a valid token | The Host name is not in `allowed_hosts` (`[rooms] allowed_hosts` for rooms). | Add the name to the list in `config.toml` and restart. |
| 413 | The request body was too large. | Send less in one call. |
| Console says `Signed out` | No login, or the session ended after 12 hours. | Run `haivemind console` and open the link. |
| Console says `The console answers loopback clients only` | You opened it from another machine. | Open it on the machine itself, through an ssh tunnel, or list your login in `console_tailscale_users`. |
| Console says `This login link is not valid` | The link was used, or it is older than 5 minutes. | Run `haivemind console` for a new one. |
| Console says `Too many attempts` | Too many bad logins from one address. | Wait a minute, then try again. |
| `refused: access changes need a person at a terminal` | Commands that grant or remove access refuse to run without a terminal. | Run it yourself in a terminal. |
| Doctor says `run chmod 700` | A data dir or the vault is readable by other users. | `chmod 700` the directory it names. |
| Doctor says `no, memories are plaintext on disk` | The disk is not encrypted, or doctor cannot tell. | Turn on full-disk encryption. |
| Doctor says `was imported from 2.x` | A token was brought over from 2.x with unknown strength. | `haivemind token add <machine>`, update the client, then `haivemind token revoke <old>`. |
| Doctor says `BROKEN at row` | The audit log was changed or damaged. | Restore from a backup and check with `haivemind audit verify`. |
| Share answer `waiting_for_person` | The room policy holds the item for you. | `haivemind share list <room>`, then `haivemind share approve <id>`. The answer says `Held for` the owner. |
| `refused by room policy:` with `secret:`, `tag:` or `too_large` | The item holds a secret, a private tag, or is larger than the room allows. | Remove that part and share again. |
| `confirm code unknown, expired, or issued for a different payload` | The confirm code is old, or you changed the payload after the preview. | Call again without a confirm code for a new preview. |
| `rooms service not reachable. Start it: haivemind serve --rooms` | The rooms process is not running. | Start it. See [Run HaiveMind as a service](run-as-a-service.md). |
| Invite page says `This invite is not valid` | The invite was used, is older than 24 hours, or a newer invite for the same name replaced it. | `haivemind room invite <room> <name>` for a new one. |
| A search misses a memory you know exists | Category `security` is left out unless you ask for it. Deleted memories are hidden. | Search with `category="security"`. |
