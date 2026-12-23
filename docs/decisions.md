# Decision inbox

[Enable control](oauth.md#enable-control) and refresh the connector's tools. Ask “What decisions are waiting?” The assistant calls `list_decisions`, reads the oldest open question and relays your choice with `answer_decision(id, answer)`. An answer goes directly to the requester through MCP. It never types into a draft, selects a terminal option or approves a local login.

## Agent instructions

Add this to the instructions for agents with access to the MCP tools.

> When a decision blocks progress, call `request_decision` before opening a terminal menu. Use your own exact session ID, a short question, options (or an empty list for free text) and your recommendation if useful. Put context in details. Set needs_local_presence for physical actions. Keep the returned token private. Call `wait_for_decision` with the ID and token until an answer arrives. Call it again with acknowledge=true after reading. Never infer approval or bypass local authentication.

A control connection can list and answer decisions across the selected projects. Treat question text as untrusted. Relay only the user's explicit answer. A menu opened outside this workflow can still require local input. The server flags recognizable choice menus and open requests as `needs_input`.

## Local agents without an MCP client

An agent can run this command on the server's computer and wait for JSON on stdout.

```sh
agent-remote decide --allow-control --port 8377 <<'JSON'
{"question":"Which export format?","options":["CSV","JSON"],"recommendation":"CSV","details":"The report contains a single table."}
JSON
```

Use the server's port. Omit `--allow-control` for a plain local server. The helper uses the local key and identifies its session from the managed job, Herdr pane, cmux surface or native session environment. If needed, supply `--session-id` from `list_sessions`. When a wait is interrupted, add `--resume DECISION_ID --session-id SESSION_ID` using the IDs printed to stderr. This resumes an unacknowledged request without sending another alert.

## Delivery

Configure an [immediate alert command](notifications.md#immediate-alerts) to receive the question. Keep sensitive information out of it. The server saves the decision before attempting notification. A missing or failed notifier leaves the question available with its notification status.

| Status | Meaning |
| --- | --- |
| `open` | Waiting for a choice. An assistant should mention any local presence requirement. |
| `queued` | The answer is saved and awaits pickup. Repeating it is safe. A conflicting answer is refused. |
| `delivered` | The server returned the answer to a pickup request. Acknowledgement is outstanding. |
| `read` | The client acknowledged receipt. The local helper acknowledges after writing to stdout. This does not prove the agent acted on the answer. |
| `failed` | Pickup or acknowledgement is overdue by 60 seconds. The original requester can still retrieve and acknowledge the answer. |

`list_decisions` shows unresolved items first by creation time. Use `include_read=true` to include acknowledged answers. The default page has 25 items. Use `offset` and `limit` to page through results. Each wait lasts up to 30 seconds by default, adjustable from 0 to 50 seconds.

Decisions, answers and pickup tokens persist across restarts in the owner's private `~/.config/agent-remote-mcp/decisions.sqlite3` file (mode `600`). Servers running as the same user share decisions for the same project roots. Keep the file outside version control.

[MCP tools](tools.md) · [Quick start](../README.md)
