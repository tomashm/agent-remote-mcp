# Agent Remote MCP

When you’re away from your desk, talk to your coding agents in voice mode on the Claude or ChatGPT mobile app.

Agent Remote MCP runs on your computer. Check on Claude Code, Codex and agy. [Enable control](docs/oauth.md#enable-control) to ask agents about code, assign work or launch new agents.

## Quick start with a fixed URL

You need macOS or Linux, Git, [uv](https://docs.astral.sh/uv/getting-started/installation/), [cloudflared](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/) and a domain on Cloudflare.

If your MCP client can reach your computer over a private network, you can use [Tailscale or another VPN](docs/vpn.md) instead of Cloudflare.

1. Sign in to your coding CLI. Run these commands from the project you want to share.

   ```sh
   uv tool install --python 3.13 git+https://github.com/tomashm/agent-remote-mcp.git
   agent-remote setup
   ```

2. Enter an unused hostname such as `mcp.example.com`. Authorize the domain in your browser to create the tunnel and DNS record.
3. Run `agent-remote serve --online` and wait for `Ready`. Leave it running. Next time, repeat only this step.

## Connect Claude or ChatGPT

- For Claude, open the `Add to Claude` link in your terminal. It fills in the name and URL.
- In [ChatGPT Plugins](https://chatgpt.com/plugins), select `+` → `Add custom MCP server`. Name it `Agent Remote MCP` and use the printed URLs.

| Field | Example with your hostname |
| --- | --- |
| Server URL | `https://mcp.example.com/mcp` |
| Optional icon | `https://mcp.example.com/icon-512.png` · [Download PNG](src/agent_remote_mcp/icons/icon-512.png?raw=true) |

Choose OAuth with automatic registration (DCR). Leave the client ID and secret blank. Run `agent-remote key --read-only` in a second terminal. Verify your hostname on the approval page, paste the key there and select `Allow access`.

Enable the connector in a chat and ask “Which sessions need my input?”

With control enabled, ask “What needs me?” The [decision inbox](docs/decisions.md) brings together questions, blocked sessions and unconfirmed deliveries. Agents can receive your answers while a terminal menu or draft stays intact.

Use [`ask_session`](docs/coordination.md) for questions. Idle agents receive them directly. Busy Claude Code and Codex sessions answer on a disposable fork. An optional coordinator can also summarize the day’s events across projects.

## Interactive sessions with cmux or Herdr

By default, `spawn_agent` starts agents in the background. With [cmux or Herdr](docs/adapters.md#choose-an-adapter), it opens interactive sessions where you can send messages, wait for replies and run [slash commands](docs/tools.md#slash-commands) like `/rename Demo` when the agent is idle.

[Enable control](docs/oauth.md#enable-control) and add `--adapter cmux` or `--adapter herdr` to your server command. For Herdr, start the server inside Herdr.

## Security

Online access starts read-only. Agent replies and terminal output can contain secrets. Only approve connections you started. Keep keys out of chats and URLs.

## Guides

- [Cloudflare tunnels](docs/tunnels.md) · [VPN](docs/vpn.md) · [Local clients](docs/local.md) · [OAuth and keys](docs/oauth.md)
- [Projects and adapters](docs/adapters.md) · [Hooks](docs/hooks.md) · [Spawn flags](docs/spawn.md) · [Notifications](docs/notifications.md)
- [MCP tools](docs/tools.md) · [Troubleshooting](docs/troubleshooting.md) · [Development](docs/development.md)
