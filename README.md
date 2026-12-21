# Ringback MCP

Use [Claude voice mode](https://support.claude.com/en/articles/11101966-use-voice-mode) to check Claude Code, Codex and agy on your Mac. The phone handles the conversation. Ringback runs in cmux, reads local sessions and code, and passes instructions to the selected agent through `agent-msg`.

> Which sessions need me? Give me the blockers first.
>
> Tell the Codex session in ringback-mcp to reproduce the failure and hold off on edits.
>
> Start a new Claude Code session in the same project to review the tests.

You start the conversation. [Ringback](https://github.com/jantomec/ringback) uses a separate phone app to ring you. This server handles requests from an MCP client and has no microphone, speech service or incoming calls.

## Mac

Requires macOS, cmux with agent hooks, the local `agent-msg` command, Git, uv and the agent CLIs. Use a dedicated cmux terminal so direct replies reach Ringback's inbox.

```sh
uv tool install --python 3.13 --editable .
ringback doctor --live
ringback serve --live --project .
```

The endpoint is `http://127.0.0.1:8377/mcp`. Keep the terminal open. Ctrl-C stops the server.

- `--live` selects projects with live cmux sessions under `~/projects` at startup. Ringback uses the enclosing Git repository or the exact directory for a session outside Git.
- `--project /path/to/repo` adds a directory. Repeat it to select several projects. With neither flag the server uses the current directory. Each name must be unique.
- `--read-only` removes all three control tools. Use it to check access before enabling delegation.
- Local clients can launch `ringback stdio --live` directly. Use an absolute executable path and include cmux and agent-msg in the client's PATH.

## Claude on iPhone

[Claude web connectors](https://support.claude.com/en/articles/11176164-use-connectors-to-extend-claude-s-capabilities) connect from Anthropic's servers. A VPN on the iPhone alone cannot reach this loopback endpoint.

1. For a temporary test, run `ringback share` in another terminal. This opens a public [Cloudflare Quick Tunnel](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) to the authenticated server. Copy the printed HTTPS URL and append `/mcp`. Ctrl-C closes the tunnel.
2. In Claude on the web, open Connectors and [add a custom web connector](https://claude.com/docs/connectors/custom/add-unlisted). Name it Ringback and enter the HTTPS URL.
3. Run `ringback key | pbcopy` on the Mac. Choose API key, send as `X-API-Key`, and paste the value. If the dialog shows Request headers, set that header to Required. Keep the key out of chats and URLs.
4. Enable Ringback in a chat on the same Claude account on iOS. Tap the waveform and ask which agents are working.

A temporary URL changes on restart. For regular use, forward a stable HTTPS hostname to `127.0.0.1:8377`, rewrite the upstream Host header to `127.0.0.1:8377`, and preserve `X-API-Key`. The connector uses Streamable HTTP. [ChatGPT lists custom MCP connections as web-only](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt).

## Tools

| Tool | Behavior |
| --- | --- |
| `list_projects` | Shows project names and whether source tools are available. |
| `list_sessions` | Filters by project, agent or state. Set `previews` for the latest assistant text. |
| `read_session` | Reads recent assistant replies. Include `message_id` for delivery and direct replies, or `include_screen` to inspect a terminal prompt. |
| `list_files`, `search_code`, `read_file`, `git_status` | Inspect tracked working copies, search literal text, read a line range or check changes. |
| `send_message` | Uses the exact live session ID. A queued message can wait for the current turn or an approval. |
| `spawn_agent` | Opens a background cmux workspace in the same checkout. Use its `launch_id` with `read_session` once the agent registers. |
| `interrupt_session` | Sends Escape to a working agent with an empty prompt. Check the result with `read_session`. |

## Access

The private key at `~/.config/ringback-mcp/api-key` grants every enabled tool. HTTP accepts `X-API-Key` or `Authorization: Bearer <key>`. Use a personal connector. Anyone who shares its credentials can direct your agents. Keep confirmation enabled for control tools.

The project list limits session selection, direct source reads and launch directories. An agent still has its usual permissions, can change files and can consume paid usage. Local approval prompts stay in the terminal. The server offers no shell command or approval tool.

Direct file reads skip hidden paths, common key and credential names, symlinks, binary files and files above 1 MiB. Code, replies and terminal text can still contain secrets. Requested content passes through the HTTPS provider and the client service.

## Checks

```sh
uv sync --locked
uv run ruff check
uv run ty check
uv run python -m unittest discover -s tests -v
uv build
```
