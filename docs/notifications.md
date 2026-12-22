# Completion notifications

Ask “Let me know when the API review finishes.” The server checks every three seconds and sends one alert when it sees a working session become idle, need input or fail. A matching direct reply also triggers a message-specific alert. An idle session must start work first. Watches stop when the server exits.

## Set up a destination

Notifications are off by default. Create `~/.config/agent-remote-mcp/notifications.toml` outside your projects, set its permissions to `600` and restart the server. For [Pushover](https://pushover.net/api), use your user key and the API token for your application.

```toml
enabled = true
notify_on_input = false

[[notifiers]]
type = "pushover"
user_key = "YOUR_USER_KEY"
app_token = "YOUR_APP_TOKEN"
```

Each `[[notifiers]]` entry receives the session title, state and up to 240 characters of the latest answer or error. This can include private data. Set `notify_on_input = true` to also alert when any allowed session needs input. Read-only servers ignore this file. Clients cannot change destinations.

## Other destinations

| Other `type` values | Settings |
| --- | --- |
| `ntfy` | Set `server_url` and `topic` for [JSON publishing](https://docs.ntfy.sh/publish/#publish-as-json). Use a protected topic and set `token` for bearer authentication. |
| `webhook` | Set `url` and an optional bearer `token`. Receives JSON with `title` and `message`. |
| `command` | Set `argv = ["/absolute/path/to/notify", "{title}"]`. Arguments and `stdin` accept `{title}` and `{message}`. Standard input defaults to `"{message}"`. |

Use HTTPS for remote destinations. Commands run directly without a shell. Keep untrusted reply text on standard input and out of shell scripts and command lines.

## Follow a session or message

Use `notify_when_done` with the session ID or launch ID. If `send_message` returned a `message_id`, include it to follow that message. Herdr uses the session ID alone.

[MCP tools](tools.md) · [Troubleshooting](troubleshooting.md)
