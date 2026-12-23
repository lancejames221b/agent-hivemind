# Run HaiveMind as a service

Linux, systemd user unit, `~/.config/systemd/user/haivemind.service`:

```ini
[Unit]
Description=HaiveMind fleet
[Service]
ExecStart=%h/.local/bin/haivemind serve
Restart=on-failure
UMask=0077
[Install]
WantedBy=default.target
```

Copy it to `haivemind-rooms.service` with `ExecStart=%h/.local/bin/haivemind serve --rooms` for rooms. Then run `systemctl --user enable --now haivemind haivemind-rooms` and `loginctl enable-linger $USER`.

Sandboxing the rooms process needs a **system** unit. On Ubuntu 24.04, AppArmor blocks unprivileged user namespaces, so a user unit silently ignores `InaccessiblePaths=`. Use `contrib/systemd/haivemind-rooms.service`: it hides the fleet store from the rooms process and sets `HAIVEMIND_HOME` to the rooms dir, which the process needs once the fleet dir is hidden. Without it the rooms process looks for `config.toml` in the hidden fleet dir. It now starts with defaults instead of crashing with a permission error, but it then ignores the fleet's config, so keep `HAIVEMIND_HOME` set. Those defaults listen on `0.0.0.0:8910`, so pass `--host 127.0.0.1` (as the unit does) if you want loopback only.

macOS, `~/Library/LaunchAgents/haivemind.plist`. Load it with `launchctl load ~/Library/LaunchAgents/haivemind.plist`:

```xml
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>haivemind</string>
  <key>ProgramArguments</key><array><string>/Users/YOU/.local/bin/haivemind</string><string>serve</string></array>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
</dict></plist>
```

For rooms, add a second plist labelled `haivemind-rooms` that adds `--rooms`.
