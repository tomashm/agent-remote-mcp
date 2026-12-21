# Agent Remote MCP

Talk to Claude Code, Codex and [agy](https://antigravity.google/docs/cli/headless/) on your computer from an MCP client. Ask for a briefing, look at the code, give a session new instructions or start another agent. Your phone handles voice.

> Which sessions need a decision? Give me the blockers first.
>
> Ask Codex in the API project to reproduce the failure. Leave the files alone.
>
> Start Claude Code in the same checkout to review the failing test.

Agent Remote MCP runs the native CLIs. Add cmux or Herdr to reach interactive sessions already open in those terminals. The same ten MCP tools work with any configuration.

## Start locally

Use macOS or Linux, Git, [uv](https://docs.astral.sh/uv/getting-started/installation/) and the agent CLIs you want. Sign in to each CLI locally. Run these commands from a project you trust.

```sh
uv tool install --python 3.13 git+https://github.com/tomashm/agent-remote-mcp.git
agent-remote doctor
agent-remote serve
```

`agent-remote serve` listens only on this computer at `http://127.0.0.1:8377/mcp`. HTTP requests require an API key. Ctrl-C stops the server and its active CLI turns.

For [Claude on iPhone](#claude-voice-on-iphone), keep the server running and use `agent-remote share` in a second terminal to get a temporary public HTTPS URL. No VPN is required. A private VPN between the computer and phone alone won't work because [Anthropic makes the connection](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

An MCP client on this computer can also start the server directly over stdio. This option needs no tunnel or API key.

```json
{
  "mcpServers": {
    "agent-remote": {
      "command": "agent-remote",
      "args": ["stdio", "--project", "/absolute/path/to/repo"]
    }
  }
}
```

If the client launches with a minimal `PATH`, give it the full executable path and add your CLI directories to its environment.

## Choose which sessions to include

| Command | What it reaches |
| --- | --- |
| `agent-remote serve` | Native CLI turns, active Claude Code sessions, loaded local Codex threads and optional hook reports. |
| `agent-remote serve --adapter cmux` | Everything above plus existing [cmux](https://cmux.com/) terminals with agent integration. |
| `agent-remote serve --adapter herdr` | Native support plus existing [Herdr](https://herdr.dev/) agent panes. Start inside Herdr. |

Run one configuration. The default stays native even inside a terminal multiplexer. Use the same flags with `doctor` and `stdio`.

- `--project /path/to/repo` selects a directory. Repeat for more projects. Names must be unique. The default is the current directory.
- `--live` adds projects with active sessions under `~/projects` at startup. The server uses the nearest Git root or the exact directory outside Git. Hook reports alone never add a project.
- `--read-only` exposes the seven inspection tools. Start here when connecting a new client.

### How control works

`spawn_agent` starts a native CLI turn in the selected working copy and returns immediately. The server keeps the last five replies in memory and uses the conversation ID for follow-ups. These handles last until the server stops.

| Agent | New sessions | Existing sessions |
| --- | --- | --- |
| Claude Code | `claude -p` and `--resume` | [`claude agents --json`](https://code.claude.com/docs/en/agent-view) supplies status. Visible replies come from local transcripts. Use a terminal adapter to send or interrupt. |
| Codex | `codex exec --json` and `exec resume` | The [local app server](https://developers.openai.com/codex/app-server/) supplies loaded threads, replies and interrupts. Messages go through `codex queue`. Standalone terminals can report state through hooks or use an adapter. |
| agy | Native JSON streams and `--conversation` | Optional hooks report state and transcript paths. A terminal adapter can send or interrupt. |

Agent Remote MCP never resumes an existing interactive conversation in a second process. It checks the live target before sending. If delivery is uncertain, check `read_session` before sending again.

cmux uses `agent-msg` when available and falls back to `cmux agent message` when the helper is absent. Delivery depends on the receiving agent's hooks. Herdr accepts prompts only for an idle, ready agent. See [optional hook setup](docs/hooks.md).

## Claude voice on iPhone

[Claude voice mode](https://support.claude.com/en/articles/11101966-use-voice-mode) can use connected tools. For a personal web connector, [Anthropic needs HTTPS on port 443](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp). The tunnel handles that public port. The MCP server stays on loopback.

1. Start `agent-remote serve --read-only` in the project. For interactive sessions add `--adapter cmux` or `--adapter herdr`.
2. For a temporary test, install [cloudflared](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/) and run `agent-remote share` in a second terminal. This creates a public [Quick Tunnel](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) to the authenticated server. Append `/mcp` to the printed HTTPS URL.
3. In Claude on the web, [add a personal custom connector](https://claude.com/docs/connectors/custom/add-unlisted) named Agent Remote MCP with that URL. Choose API key and send it as `X-API-Key`. On a Mac, copy the key with `agent-remote key | pbcopy`. If your dialog only offers request headers, enter that header there. Keep the key out of URLs and chats.
4. Enable Agent Remote MCP in a chat on the same Claude account on iOS. Tap the waveform and ask which projects it sees. To delegate work, restart the server without `--read-only` and refresh the connector's tools.

Ctrl-C in the tunnel terminal closes the public route. Its URL changes each time.

For a stable URL, use a named Cloudflare Tunnel or [Tailscale Funnel](https://tailscale.com/docs/use-cases/application-testing/share-local-dev-server-with-internet) with a reverse proxy. Forward HTTPS on port 443 to `127.0.0.1:8377`, set the upstream Host header to `127.0.0.1:8377` and preserve the API key header. The server uses Streamable HTTP with JSON responses.

[Tailscale Serve](https://tailscale.com/docs/features/tailscale-serve) and Nebula provide private network access. They work for a client that connects directly through that network. Anthropic's cloud service is outside it.

[OpenAI lists custom MCP connections as web-only](https://help.openai.com/en/articles/12584461-connecting-custom-mcp-servers-in-chatgpt). Use Claude for this custom connector on iPhone.

## MCP tools

| Tool | Purpose |
| --- | --- |
| `list_projects` | Get allowed project names and Git availability. |
| `list_sessions` | Filter by project, agent or state. Set `previews` for a briefing. Check `can_send`, `can_interrupt` and `has_screen`. |
| `read_session` | Get recent replies. Request `include_screen` for a terminal view or pass a `message_id` returned by a send. Output marked `terminal` can include prompts. |
| `list_files`, `search_code`, `read_file`, `git_status` | Find tracked paths, search literal text, read current lines and inspect changes. |
| `spawn_agent` | Start `claude`, `codex` or `agy` in a project. Use the returned `launch_id` as the session ID. |
| `send_message` | Give one session a follow-up. A queued message can take time. Check `read_session` for the result. |
| `interrupt_session` | Request cancellation of a running turn. Check its subsequent state. |

## Access and privacy

The key in `~/.config/agent-remote-mcp/api-key` grants every enabled HTTP tool. Send `X-API-Key` or `Authorization: Bearer <key>`. Anyone with the key and a route to this server can use those tools. Keep confirmation enabled for control tools. Use a personal connector because an organization can share a connector's credentials.

The project list limits session selection, direct source reads and launch directories. Agents retain their own permissions and can change files or incur usage. The server never grants approvals. A headless CLI may deny an action that requires approval. Interactive approvals stay in the terminal.

Source reads use tracked working copies at Git roots and skip hidden paths, common credential names, symlinks, binary files and files above 1 MiB. Code, session replies and terminal output may still contain secrets. Requested data passes through the client service and any HTTPS provider.

## Development

```sh
uv sync --locked
uv run ruff check
uv run ty check
uv run python -m unittest discover -s tests -v
uv build
```

Tests use CLI stand-ins, local sockets and temporary projects. They require no model credentials.

Inspired by [@jantomec](https://github.com/jantomec)’s work on voice control for Claude Code. You start the conversation in your MCP client. The server has no microphone, transcription service or outbound calling.
