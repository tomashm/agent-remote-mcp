# Notifications

Ask “Send me a push when the API review finishes.” With a destination configured, the assistant can register a watch. The server checks about every three seconds and sends an alert when the session becomes idle, needs input or fails. A matching direct reply also triggers a message-specific alert. Watches stop when the server exits.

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

For requested watches, each `[[notifiers]]` entry receives the project, session title, state and up to 240 characters of the latest answer or error. This can include private data. Set `notify_on_input = true` to also alert when any allowed session needs input. Read-only servers ignore this file. Clients cannot change destinations.

## Other destinations

| Other `type` values | Settings |
| --- | --- |
| `ntfy` | Set `server_url` and `topic` for [JSON publishing](https://docs.ntfy.sh/publish/#publish-as-json). Use a protected topic and set `token` for bearer authentication. |
| `webhook` | Set `url` and an optional bearer `token`. Receives JSON with `title` and `message`. |
| `command` | Set `argv = ["/absolute/path/to/notify", "{title}"]`. Arguments and `stdin` accept `{title}` and `{message}`. Standard input defaults to `"{message}"`. |

Use HTTPS for remote destinations. Commands run directly without a shell. Keep untrusted reply text on standard input and out of shell scripts and command lines.

## Immediate alerts

Use `notify_user` for an action the user must take, a failure or an explicitly requested alert. Include the session ID so the server can add the project name. Otherwise put the project and subject in the title. Use [`request_decision`](decisions.md) to collect an answer. Set `allow_manual = true` on one command in your private `notifications.toml` (mode `600`). For example, choose a program that accepts a title as its first argument and reads the message from standard input.

```toml
[[notifiers]]
type = "command"
allow_manual = true
argv = ["/absolute/path/to/notify", "{title}"]
stdin = "{message}"
```

Restart the server and refresh the connector's tools. Only control clients can request an immediate alert. They supply a message (up to 1000 characters) and an optional single-line title (up to 100 characters). The server runs just the selected command, even when other destinations are configured for completion alerts. Keep secrets out of both fields.

An agent without an MCP connection can call the same tool through a trusted local server running with `--allow-control`.

```sh
printf '%s\n' 'Please review the pending approval.' | agent-remote notify --allow-control --port 8377
```

Use the server's port. For plain local `serve`, omit `--allow-control`. The CLI reads the matching private key and contacts only `127.0.0.1`. The command runs with the server's environment, so the calling agent needs no notification credentials.

The server logs the time and command outcome to stderr. A successful result means the command exited with status zero. It cannot confirm device delivery or grant approval. The timeout is ten seconds.

## Find the source of an alert

Ask “Who just notified me and what did they need?” With control access, `what_needs_me` returns the latest event for up to five sessions in `recent_attention`, newest first. These events can include resolved items. Check `items` for outstanding work. `list_sessions` and `read_session` include `last_attention` with a UTC timestamp, `seconds_ago`, event kind and a short summary.

Pass the exact `session_id` to `notify_user` when available. The local `agent-remote notify` command detects its session like `decide` or accepts `--session-id`. Alerts without a session do not get attributed to an agent. Decision questions, detected input requests, delivery problems and completion alerts also update the record. Repeated checks of one open prompt keep the original timestamp.

The server keeps the latest event per project root and session and a chronological event log in its private decision database. A summary can include up to 160 characters from a question or notification. To change the defaults, create `~/.config/agent-remote-mcp/attention.toml` with permissions `600` and restart the server.

```toml
retention_days = 7
include_summary = true
```

Use `include_summary = false` for timing and kind only, or `retention_days = 0` to disable this history. Expired entries in selected projects are removed when history is read. This setting leaves decision records and alert delivery unchanged.

## Live session status

The control server polls the configured projects even without a notifier. `what_needs_me` also checks on demand. `session_counts` covers the full roster. Page `sessions` and `items` with the same offset and limit, using `session_count` and `count` respectively.

- `waiting_for_user` includes open decisions, permissions, live menus and local authentication. Unsent text only needs attention when it blocks a pending delivery. The delivery then includes `blocked_by: "draft"`. The server preserves the field and never includes its contents in an alert. Check `items` for the reason, available choices and `age_seconds`. Inferred waits start at first observation. The server stores a fingerprint and timestamps to recognize the same prompt across restarts.
- `working` and `finished` refer to the current turn. Local commands and injected context do not start turns. After two minutes without new activity, the monitor checks old busy signals against the terminal, provider log and running commands. A completed reply and idle prompt indicate a finished turn. A finished turn can have an unrelated outstanding delivery.
- `blocked` includes failures, suspended processes and sessions without reliable activity evidence. Check the reason and discovery warnings before reporting that all work has stopped.

A helper marked `observation_only` never inherits the parent terminal. The server checks available provider logs and local process state. An explicit Touch ID prompt or a verified authentication helper can require local presence. An SSH process alone proves no such wait. System dialogs without a signal tied to the session can go undetected. Use a [decision](tools.md) with `needs_local_presence=true` when possible. The monitor never approves a prompt.

## Attention alerts

Set `notify_on_attention = true` above the first `[[notifiers]]` in the private file. Enable `allow_manual` on one command. This setting defaults to false. The command receives the project, the session title when available and a reason such as a terminal choice or a failed delivery. It never copies a terminal screen or draft. Decision requests still send their own question immediately.

Set `attention_delay_seconds` above the first notifier to choose the wait before a push. The default is 60 seconds. Terminal prompts must survive two scans. Open decisions and permission requests keep their immediate notifications and get one reminder if still open after the delay. A native notification route takes precedence. Set the delay to zero for two-scan terminal alerts without extra decision or permission reminders. Failed deliveries and overdue answers, sends or launches also trigger a reminder. The grace period for missing receipts is 60 seconds. Messages queued behind a working agent stay quiet until the agent is free. New items share one alert per check. The server remembers alerts across restarts for up to seven days and retries a failed command on the next check.

Keep `notify_on_input = false` to omit reply excerpts from automatic input reminders. If enabled, the existing session alerts with excerpts take priority for terminal input.

## Automatic updates

Place these options above the first `[[notifiers]]` in the private configuration. Failure alerts default to off. Background recovery defaults to on when notifications are enabled.

```toml
notify_on_failure = true
auto_wake = true
```

- Failure monitoring covers native sessions, cmux and Herdr. A working turn that fails triggers an alert with the project and session title. If every destination fails, the server retries after a minute for up to a day. A short external turn between scans can go unseen.
- Delivery, read and normal completion events stay in the conversation. They never trigger automatic pushes, even with older settings. The legacy `notify_on_completion` setting enables failure alerts unless `notify_on_failure` overrides it. The legacy `notify_on_delivery` setting only enables faster receipt checks.
- Automatic recovery checks the original queued message, sender, project and terminal. It can nudge an idle agent twice in the first day, starting after 15 seconds with at least 45 seconds between attempts on a terminal. It never resends the task or chooses a menu item. A draft, decision or uncertain identity blocks typing. Other adapters lack matching inbox receipts. Check their replies before retrying.
- With [automatic follow-up](coordination.md#automatic-follow-up) enabled, the chief can also remind an idle agent to collect a saved decision. The same `auto_wake` switch covers both reminders. A pickup attempt gives the agent a minute to respond before an overdue alert.

Attention alerts enable checks about every three seconds plus scan time, including idle terminals. Keep `notify_on_attention` enabled for stalled deliveries and terminal prompts. Ask for `what_needs_me` to see the age and reason for each unresolved delivery.

### During a conversation

Use `wait_for_events(after=event_cursor)` with the cursor from `what_needs_me`. Reuse the returned `cursor` even after a timeout. Each client can independently read up to 25 events at a time in order. Omit `after` to start now or use zero for retained history. A wait lasts up to 50 seconds. Use `timeout_seconds=0` to poll once. The history settings above also apply to this control-only tool. Pending automatic notifications can retain routing metadata for up to one day.

The client must keep a wait open or poll at conversational pauses. The server cannot start speech in a suspended app. Configured phone alerts work independently of a conversation.

## Follow a session or message

Only when the user asks for a push, call `notify_when_done(session_id=launch_id)` immediately after spawning. Use conversational waits for routine follow-up. If the same answer was already pushed with a session ID while the watch was active, the watch skips the duplicate. For a message, use the returned `session_id` and any `message_id`. Herdr uses the session ID alone. Check for `watching=true` before reporting that the watch is active. This confirms registration only. If every destination fails, the server tries the same alert up to three times in total.

A session watch can detect a new assistant reply between scans. For a launch observed working, the server also remembers the start for two minutes so a watch can catch a fast finish. An old idle session waits for new work. Terminal redraws never count as replies.

[MCP tools](tools.md) · [Troubleshooting](troubleshooting.md)
