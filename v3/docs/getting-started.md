# Get started in 5 minutes

You need Python 3.11 or later.

## Install and start

```sh
pipx install haivemind
pipx ensurepath   # or: uv tool update-shell
# open a new terminal so `haivemind` is on PATH
```

You should see `haivemind` listed as installed. `uv tool install haivemind` works too.

```sh
haivemind init
```

You should see a data dir, a config file, and a token for this machine. The token is shown once. Store it like a password. `init` also prints a ready Claude Code command. Running `init` again changes nothing.

```sh
haivemind serve
```

The server now listens on `127.0.0.1:8900`. Leave it running, or see [Run HaiveMind as a service](run-as-a-service.md).

```sh
curl -s 127.0.0.1:8900/health
```

You should see `"status":"healthy"`.

## Connect your first agent

Paste the command `init` printed into your terminal. For Claude Code it starts with `claude mcp add --transport http haivemind`. Restart the agent so it loads the new tools.

Other machines: run `haivemind join` on them. Other clients: `haivemind connect hermes|omp|codex|json <machine>`. See [Add another machine](add-a-machine.md).

## Try it

Say these to your agent:

1. "Remember that the staging database is called atlas."
2. "Search HaiveMind for atlas."
3. "What did we store recently?"

The agent should store the note, find it, and list it.

## Look for yourself

```sh
haivemind status
```

You should see the server is up and how many memories you have.

```sh
haivemind doctor
```

Each line starts with `ok`, `WARN` or `FAIL`. A `FAIL` means fix it now. A `WARN` means fix it soon.

### The console

The console is a web page for you, the owner. It needs a login. Until you log in, every page says "Signed out". Set `owner = "Your name"` in `config.toml` if you want your name in the header, and open Help in the console for a short tour.

```sh
haivemind console
```

You should see a one-time link. Open it in your browser within 5 minutes. It works once. After that you stay signed in for 12 hours on that browser.

By default only the machine itself can reach the console. Other machines get "The console answers loopback clients only". Agents cannot open it: a machine token does not work there.
