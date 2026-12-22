# Troubleshooting

Run `agent-remote doctor` from the same directory and environment as the server. Include the same `--project`, `--live` and `--adapter` options. It checks installed programs and counts sessions without sending messages.

## Setup or connection fails

| Symptom | What to check |
| --- | --- |
| Cloudflare cannot route the hostname | Authorize the domain that owns the hostname and choose an unused subdomain. Run `agent-remote setup --repair` if a saved tunnel lost its DNS record. |
| Setup is incomplete | Run `agent-remote setup` again. If the tunnel credentials file is missing, restore it from your private backup. |
| The server never prints `Ready` | Check DNS and the tunnel connection. The server expects an authentication challenge at the public `/mcp` URL. A browser returning `401` there without credentials is normal. |
| OAuth discovery fails | Use the fixed HTTPS URL ending in `/mcp`. A temporary tunnel has no OAuth issuer. Check the [proxy routes](oauth.md#other-https-proxies) if you manage the proxy. |
| Sign-in fails after a restart | Check the hostname, access level and [key command](oauth.md#api-keys). Reconnect after switching modes, rotating a key or revoking a client. |
| The icon upload fails | Download [the 512 px PNG](../src/agent_remote_mcp/icons/icon-512.png?raw=true) or use `Download PNG` on the approval page. The file fits the 10 KB limit. |

## Sessions or tools are missing

- Start from the correct project or specify it with `--project`. Check the [adapter guide](adapters.md) for which sessions each CLI exposes.
- If you can only read sessions, check the server's access level. [Enable control](oauth.md#enable-control), reconnect and refresh the client's tools.
- If an agent never registers, look for a local sign-in, trust or approval prompt. Check `list_sessions` before retrying a launch. Check `read_session` before resending a message.
- If a notification never arrives, check [the private configuration](notifications.md), restart the server and request a new watch. Watches expire when the server stops.

## Claude still asks for approval

Claude can keep an old tool list after a server restart. In Claude Desktop, open `Plugins`, select the connector and choose `… → Refresh tools list`. Under `Permissions`, check each tool's description and saved permission.

Claude groups tools that can make changes under `Write/delete tools`, including tools with `destructiveHint: false`. To check the server's [approval hints](spawn.md#mcp-approval-prompts), inspect the `annotations` in an authenticated MCP `tools/list` response. Claude decides when to ask for approval.

## After sleep

The computer must be awake to answer requests. Restart `agent-remote serve --online` if the connection does not recover. A [saved tunnel](tunnels.md#saved-tunnel) keeps its address. A Quick Tunnel gets a new address, so update the connector.

[Quick start](../README.md) · [Cloudflare tunnels](tunnels.md)
