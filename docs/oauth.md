# OAuth and API keys

The [fixed URL setup](../README.md#quick-start-with-a-fixed-url) enables OAuth for Claude and ChatGPT. The server accepts callbacks from those two services. A client can register without gaining access to any projects.

## Approve a connection

1. Add `https://mcp.example.com/mcp` with your own hostname in [Claude](https://claude.com/docs/connectors/custom/add-unlisted) or [ChatGPT](https://developers.openai.com/plugins/deploy/connect-chatgpt).
2. Choose OAuth. If asked for a client type, select [dynamic client registration](https://developers.openai.com/plugins/build/auth) (DCR). Leave the client ID and secret blank.
3. Verify the hostname, app and permissions on the approval page. Enter the matching server key and select `Allow access`. Never put this key in a URL, chat or OAuth client secret field.

On macOS, append `| pbcopy` to the key command to copy the key without displaying it.

On iPhone, enable the connector in a chat on the same account and try [Claude voice mode](https://support.claude.com/en/articles/11101966-use-voice-mode).

## Enable control

Stop the read-only server with Ctrl-C and restart it from the project you want to control.

```sh
agent-remote serve --online --allow-control
```

In a second terminal, run `agent-remote key --allow-control`. Reconnect the client with the control key and refresh its tools. Keep confirmation enabled for sending messages, launching agents, interrupting work and requesting notifications.

For interactive terminals, add [`--adapter cmux` or `--adapter herdr`](adapters.md). To return to read-only access, restart without `--allow-control` and reconnect with the read-only key.

## Revoke access

Run `agent-remote oauth-clients` to list approved clients. Use the ID from that list to remove one registration and its tokens.

```sh
agent-remote oauth-clients --revoke CLIENT_ID
```

Approvals survive restarts with the same OS account, hostname, access level and key. The local port can change. Each client has one active grant. Access tokens expire after 15 minutes. Refresh tokens rotate on use and expire 30 days after sign-in. Reusing an old refresh token ends the grant.

Keep `~/.config/agent-remote-mcp/oauth.sqlite3` private (mode `600`). It holds client registrations, secrets for confidential clients and hashes of issued tokens.

## API keys

The server generates a separate 256-bit key for each access level under `~/.config/agent-remote-mcp/` (mode `600`). Keys persist across restarts and apply to all servers at the same access level under your OS account.

| Server mode | Key command | Access |
| --- | --- | --- |
| Online or VPN default, or explicit `--read-only` | `agent-remote key --read-only` | Inspection |
| `--allow-control` | `agent-remote key --allow-control` | Inspection and control |
| Plain local `serve` | `agent-remote key` | Inspection and control on loopback |

For direct key authentication, send one header on every MCP request, either `X-API-Key` or `Authorization: Bearer <key>`. Missing or invalid credentials produce HTTP `401` before tool discovery.

To replace a key, add `--rotate` to the matching command. For example, `agent-remote key --read-only --rotate` invalidates that key and the OAuth tokens tied to it. Update affected clients. Work already in progress continues.

### Claude with an API key

For a [Quick Tunnel](tunnels.md#quick-tunnel), open the printed `Add to Claude` link and choose API key authentication. Send the key as `Authorization: Bearer` or `X-API-Key`. Use a personal connector because everyone with access to that connector shares its credential. When the URL changes, add the connector again.

## Other HTTPS proxies

When managing your own proxy, run `agent-remote serve --oauth-hostname mcp.example.com --read-only` with your hostname. The server binds tokens to the exact MCP resource, key and access level. Forward these routes and disable request body logging.

- `/mcp`, `/authorize`, `/login`, `/register`, `/token`, `/revoke`
- `/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource`, `/.well-known/oauth-protected-resource/mcp`
- For icons, allow GET and HEAD on `/icon.svg`, `/icon-32.png`, `/icon-64.png`, `/icon-192.png`, `/icon-512.png`, `/favicon.ico` and `/apple-touch-icon.png`.

The server embeds a 64 px PNG in `serverInfo.icons`. With OAuth enabled, it also advertises 32, 192 and 512 px PNGs on the public hostname. Anyone can download these images.

## Access and privacy

Anyone with a valid key and a route to the server can use its tools. Limit [which projects you share](adapters.md#select-projects). The list scopes direct reads, session selection and launch directories. Agents run with their own permissions and [spawn flags](spawn.md). They can edit files and incur usage charges.

Direct source reads use tracked working copies at Git roots and skip hidden paths, common credential names, symlinks, binary files and files above 1 MiB. Code, replies and terminal output may still contain secrets. Requested data passes through the client service and any HTTPS provider.

[Quick start](../README.md) · [Troubleshooting](troubleshooting.md)
