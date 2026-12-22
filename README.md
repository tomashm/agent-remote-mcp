# Agent Remote MCP

Talk to Claude Code, Codex and [agy](https://antigravity.google/docs/cli/headless/) on your computer from an MCP client. Ask for a briefing, look at the code, give a session new instructions or start another agent. Your phone handles voice.

> Which sessions need a decision? Give me the blockers first.
>
> Ask Codex in the API project to reproduce the failure. Leave the files alone.
>
> Start Claude Code in the same checkout to review the failing test.

Agent Remote MCP runs the native CLIs. Add cmux or Herdr to launch interactive agents and reach sessions already open in those terminals. All three share the same inspection, control and optional notification tools.

## Install

Use macOS or Linux, Git, [uv](https://docs.astral.sh/uv/getting-started/installation/) and the agent CLIs you want. Sign in to each CLI locally. Run these commands from a project you trust.

```sh
uv tool install --python 3.13 git+https://github.com/tomashm/agent-remote-mcp.git
agent-remote doctor
```

## Quick start with a fixed URL

Install [cloudflared](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/) and pick an unused subdomain on a domain you manage in Cloudflare. Run these commands from your project.

```sh
agent-remote setup
agent-remote serve --online
```

Enter a hostname such as `mcp.example.com` and authorize its domain in the browser. Setup creates a dedicated tunnel and DNS record. When you see `Ready`, [connect ChatGPT or Claude with OAuth](#connect-with-oauth) using the printed HTTPS URL. Run `agent-remote key --read-only` in a separate terminal and enter the key only on your server's approval page.

Ctrl-C stops both processes. Next time, run only `agent-remote serve --online`. The URL stays the same. Add `--allow-control` and approve with the control key if you want to send messages, interrupt sessions or start agents.

### ChatGPT

When adding a [custom MCP server in ChatGPT](https://chatgpt.com/plugins), paste the two URLs printed by `setup` and `serve --online` into the matching fields. For example, use `https://mcp.example.com/mcp` for **Server URL** and `https://mcp.example.com/icon-512.png` for **Icon**. Use your own hostname. You can also copy the icon URL or download the PNG from the OAuth approval page.

## Choose a connection

| Client | Command |
| --- | --- |
| [ChatGPT or Claude with OAuth](#connect-with-oauth) | [Set up a fixed URL](#quick-start-with-a-fixed-url), then `agent-remote serve --online` |
| [Claude on iPhone](#claude-voice-on-iphone) or another hosted client | `agent-remote serve --online` |
| Client on this computer | `agent-remote serve` |
| Client on your [Tailscale](#private-vpn) network | `agent-remote serve --vpn tailscale` |
| Client on [Nebula or another VPN](#private-vpn) | `agent-remote serve --vpn 192.168.100.23` using this computer's VPN IP |

Plain `serve` listens only at `http://127.0.0.1:8377/mcp`. Online mode adds a public Cloudflare Tunnel to that local server. VPN mode binds only to the selected IP. Every MCP request needs the [key for the selected access level](#access-and-privacy) or an approved OAuth access token. Remote connections start read-only. Use `--port` to change the local port. Ctrl-C stops the server, its background turns and any tunnel it started. Interactive terminals stay open.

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
| `agent-remote serve --adapter cmux` | Everything above plus existing [cmux](https://cmux.com/) terminals and new interactive workspaces. |
| `agent-remote serve --adapter herdr` | Native support plus existing [Herdr](https://herdr.dev/) agent panes and new interactive workspaces. Start inside Herdr. |

Run one configuration. The default stays native even inside a terminal multiplexer. Use the same flags with `doctor` and `stdio`.

- `--project /path/to/repo` selects a directory. Repeat for more projects. Names must be unique. The default is the current directory.
- `--live` adds projects with active sessions under `~/projects` at startup. The server uses the nearest Git root or the exact directory outside Git. Hook reports alone never add a project.
- `--read-only` exposes eight inspection tools. This is the default for `--online` and `--vpn`. Session replies, code and terminal output can still contain secrets.
- `--allow-control` enables sending, interrupting and launching agents over HTTP with a separate key. Keep the project list small.

### How control works

With `--adapter cmux` or `--adapter herdr`, `spawn_agent` opens a new workspace in the selected project without moving focus. It waits for the agent to register on that terminal and returns the same ID as `list_sessions`. Use it to send a follow-up during a turn, read the screen, wait for replies or request a notification. Interactive sessions stay in the terminal when the server restarts.

If startup times out, check the new workspace for sign-in or project trust prompts. Check `list_sessions` before retrying. Once the server requests a workspace, it never submits a second copy of the task automatically.

The server uses background turns in native mode or when it cannot reach the selected adapter before launch. It keeps the last five replies in memory and uses the conversation ID for follow-ups between turns. Background handles last until the server stops.

| Agent | Background turns | Interactive sessions |
| --- | --- | --- |
| Claude Code | `claude -p` and `--resume` | [`claude agents --json`](https://code.claude.com/docs/en/agent-view) supplies status. Visible replies come from local transcripts. Use a terminal adapter to send or interrupt. |
| Codex | `codex exec --json` and `exec resume` | The [local app server](https://developers.openai.com/codex/app-server/) supplies loaded threads, replies and interrupts. Messages go through `codex queue`. Standalone terminals can report state through hooks or use an adapter. |
| agy | Native JSON streams and `--conversation` | Optional hooks report state and transcript paths. A terminal adapter can send or interrupt. |

Agent Remote MCP never resumes an existing interactive conversation in a second process. It checks the live target before sending. If delivery is uncertain, check `read_session` before sending again.

cmux uses `agent-msg` when available and falls back to `cmux agent message` when the helper is absent. Delivery depends on the receiving agent's hooks. See [optional hook setup](docs/hooks.md).

Herdr uses `agent start` in the new workspace and `agent prompt` for the task and follow-ups. It accepts messages while an agent is working if the terminal is ready for input. A blocked prompt needs local attention. Herdr has no cmux inbox, so use the session ID alone to wait for a reply or request a notification.

You can run `--adapter cmux` from a regular terminal or a launchd job. The server checks common CLI install locations and lets cmux discover its socket, respecting `CMUX_SOCKET_PATH` and your socket access settings. Run `agent-remote doctor --adapter cmux` in the same environment to check connectivity.

Outside cmux, the first message to a cmux session opens an unfocused workspace named `Agent Remote MCP Inbox` for replies. The server saves only its workspace and surface IDs in `~/.cache/agent-remote-mcp/cmux-inbox` with permissions `600`. Reading or waiting never opens a workspace.

### Flags for spawned agents

By default the server adds no extra arguments. To set per-agent flags, create `~/.config/agent-remote-mcp/spawn.toml` with permissions `600`. Restart `serve` or `stdio` after editing it. Read-only servers ignore this file.

```toml
[claude]
extra_args = ["--model", "sonnet"]
skip_permissions = false

[codex]
extra_args = ["--sandbox", "workspace-write"]

[agy]
extra_args = ["--effort", "medium"]
```

Each array item is one literal argument. Leave prompt input, output format, working directory and resume IDs to the server. Keep secrets out of command-line arguments. Both interactive launches and background turns use these settings. The interactive CLI receives the initial task as a process argument, which may be visible to local process monitors. Existing interactive sessions keep their own settings. MCP clients cannot supply or override flags.

Use `skip_permissions = true` only in an isolated environment. Every control client can start agents with these permissions. [Claude Code](https://code.claude.com/docs/en/cli-reference) and [agy](https://antigravity.google/docs/cli/headless/) receive `--dangerously-skip-permissions`. [Codex](https://developers.openai.com/codex/cli/reference/) receives `--dangerously-bypass-approvals-and-sandbox`, which also disables sandboxing. Remove any conflicting `--sandbox` setting first.

## Claude voice on iPhone

[Claude voice mode](https://support.claude.com/en/articles/11101966-use-voice-mode) can use connected tools. [Anthropic connects from its cloud over HTTPS on port 443](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp). Putting your iPhone and computer on the same VPN does not give Anthropic access.

1. Install [cloudflared](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/downloads/) on the computer. Run `agent-remote serve --online` in your project. Add `--adapter cmux` or `--adapter herdr` for interactive sessions.
2. Wait for `Ready` and open the printed `Add to Claude` link. It fills in the server URL and the name `Agent Remote MCP`. The link contains no key. If you [add the connector manually](https://claude.com/docs/connectors/custom/add-unlisted) by pasting the public URL, Claude may suggest the tunnel hostname as the name.
3. Choose API key and send it as `Authorization: Bearer` or `X-API-Key`. On a Mac, copy the key with `agent-remote key --read-only | pbcopy`. Paste it into Claude’s API key field. Keep keys out of URLs and chats.
4. Enable the connector in a chat on the same Claude account on iOS. Tap the waveform and ask which projects it sees. To delegate work, restart with `--online --allow-control`. Copy the control key with `agent-remote key --allow-control | pbcopy`, update the key in Claude and refresh the tools. Update the URL too if you use a Quick Tunnel.

Without setup, `serve --online` starts a [Quick Tunnel](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) that needs no account or domain. Each start gets a new address. The CLI checks for an authentication challenge over HTTPS without sending your key. It shuts the Quick Tunnel down if the check fails after retries.

To share an existing `agent-remote serve --read-only` server, run `agent-remote share` in another terminal. For control, specify `--allow-control` on both commands. `share` refuses a plain local server or a permissions mismatch. Ctrl-C in the second terminal closes only the tunnel.

## Connect with OAuth

The [quick start](#quick-start-with-a-fixed-url) enables OAuth automatically. Skip to step 1 if you used it. If you already manage a [local Cloudflare Tunnel](#manage-the-tunnel-locally), you can run these commands in separate terminals with your hostname and credentials file.

```sh
agent-remote serve --oauth-hostname mcp.example.com --read-only
agent-remote share --hostname mcp.example.com --read-only \
  --tunnel-credentials ~/.cloudflared/YOUR-TUNNEL-ID.json
```

Replace `--read-only` with `--allow-control` on both commands for agent control. The server uses its configured hostname as the issuer and binds tokens to the exact MCP resource, current key and access level. Restart `share` after enabling OAuth. A different HTTPS proxy must forward `/mcp`, `/authorize`, `/login`, `/register`, `/token`, `/revoke`, `/.well-known/oauth-authorization-server` and both `/.well-known/oauth-protected-resource` and `/.well-known/oauth-protected-resource/mcp`. Disable request body logging.

1. In [ChatGPT Plugins](https://chatgpt.com/plugins), select **+** and **Add custom MCP server**. In Claude, add a custom connector. Name it **Agent Remote MCP** and use `https://mcp.example.com/mcp` with your hostname.
2. Choose **OAuth** with [dynamic client registration](https://developers.openai.com/plugins/build/auth) (DCR). Leave the client ID and secret blank. The server accepts only ChatGPT and Claude callbacks. Registration alone grants no access.
3. Start the connection. Check the hostname, requesting app and permissions on the approval page. On macOS, run `agent-remote key --read-only | pbcopy` or `agent-remote key --allow-control | pbcopy` for the selected mode. Paste the key only into the password field on your server. Never put it in a URL, chat or OAuth client secret field.
4. Approve and try “List my coding sessions.” Existing API key clients can keep using their current headers.

Restarting the server keeps existing OAuth approvals. Use the same OS account, HTTPS hostname, access level and key. Your local port can change. Access tokens expire after 15 minutes. Refresh tokens rotate on use and expire 30 days after sign-in. Reusing an old refresh token ends that client's grant. Each client has one active grant. Run `agent-remote oauth-clients` to list approvals and `agent-remote oauth-clients --revoke CLIENT_ID` to remove one registration and its tokens. Rotating the server key also invalidates OAuth tokens for that access level. Keep `~/.config/agent-remote-mcp/oauth.sqlite3` private (mode `600`). It holds client registrations, including client secrets for confidential clients, and hashes of issued tokens.

### Server icon

The first entry in `serverInfo.icons` embeds a 64 px PNG so clients can display it without a separate download. With `--oauth-hostname`, the server also advertises 32, 192 and 512 px PNGs on the configured HTTPS origin. Browsers can load the public icons across origins without credentials. If your client lets you upload a logo, use the [512 px PNG](src/agent_remote_mcp/icons/icon-512.png).

Named tunnels include the public icons automatically when OAuth is enabled. After upgrading, restart `serve --online` or both processes if you run `serve` and `share` separately. If you manage your own HTTPS proxy, allow GET and HEAD for `/icon.svg`, `/icon-32.png`, `/icon-64.png`, `/icon-192.png`, `/icon-512.png`, `/favicon.ico` and `/apple-touch-icon.png`.

### Stable Cloudflare URL

A [named tunnel](https://developers.cloudflare.com/tunnel/concepts/) keeps the same address across restarts. The [quick start](#quick-start-with-a-fixed-url) manages one tunnel on this computer. You can also give the hostname on the command line with `agent-remote setup mcp.example.com`.

- Repeating setup for the same hostname reuses the saved configuration. If DNS setup failed, retry with an unused name. Use `agent-remote setup --repair` to recreate a missing record. Setup never requests a DNS overwrite. Switching names leaves the previous DNS record in Cloudflare.
- Setup uses [cloudflared login](https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/create-local-tunnel/) in a temporary directory. Select the domain that owns the hostname. To use an existing account certificate for this domain, pass `--origin-cert ~/.cloudflared/cert.pem` to setup.
- Keep `~/.config/agent-remote-mcp/cloudflare/` private. It contains the hostname and `credentials.json` for running the tunnel. A login certificate created during setup is discarded. Back up the tunnel credentials outside your projects.
- Plain `serve`, VPN, stdio and standalone `share` ignore the saved tunnel. An explicit `--tunnel-token-file` overrides it. An incomplete setup stops `serve --online` before it publishes anything.

#### Manage the tunnel locally

[Create a named tunnel with cloudflared](https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/create-local-tunnel/) and [route your hostname to it](https://developers.cloudflare.com/tunnel/concepts/routing/). Keep the generated credentials JSON outside your projects, readable only by your user. Replace the hostname and file path below.

Run these commands in separate terminals. For control, replace `--read-only` with `--allow-control` on both. If you change the port, pass the same `--port` to both.

```sh
agent-remote serve --read-only
agent-remote share --read-only --hostname mcp.example.com \
  --tunnel-credentials ~/.cloudflared/YOUR-TUNNEL-ID.json
```

`share` routes `/mcp` and, when enabled, the OAuth endpoints on that hostname to the local server. Other paths return `404`. Wait for the verified `Add to Claude` link. The tunnel credentials stay on your computer. Claude uses the Agent Remote API key.

#### Manage the tunnel in the Cloudflare dashboard

[Create a dedicated, remotely managed Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/get-started/). Add a published application route for your hostname, for example `mcp.example.com`. Set the service to `http://127.0.0.1:8377` and [HTTP Host Header](https://developers.cloudflare.com/tunnel/reference/origin-parameters/#httphostheader) to `127.0.0.1:8377`. Change both ports if you use `--port`.

Save only the tunnel token in a private file outside your projects. Use [cloudflared 2025.4.0 or later](https://developers.cloudflare.com/tunnel/reference/run-parameters/#token-file).

```sh
chmod 600 ~/.config/agent-remote-mcp/cloudflare.token
agent-remote serve --online --tunnel-token-file ~/.config/agent-remote-mcp/cloudflare.token
```

Use `https://mcp.example.com/mcp` with your own hostname in Claude. To [prefill the connector name with Claude Code](https://code.claude.com/docs/en/mcp#add-a-connector-from-your-terminal), run `claude mcp add --web "Agent Remote MCP" https://mcp.example.com/mcp` with that hostname. Give the tunnel token only to `cloudflared`. Claude uses the Agent Remote API key.

For a long-lived endpoint, protect the entire hostname with [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/). Create a Service Auth policy restricted to one [service token](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/), enable Protect with Access on the tunnel and keep the MCP key. This requires separate configuration in Cloudflare. The client must send `CF-Access-Client-Id` and `CF-Access-Client-Secret` alongside `X-API-Key`. [Claude restricts custom header names](https://claude.com/docs/connectors/custom/add-unlisted#authenticate-with-request-headers). If Claude rejects them, configure [single-header authentication](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/#authenticate-with-a-single-header) in Access and use `X-Auth-Token` for the service token.

### Sleep and wake

The computer must be awake to answer requests. Restarting a Quick Tunnel gives you a new URL and [Claude requires adding the connector again](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp).

After sleep, restart `agent-remote serve --online` if the connection does not recover. A saved tunnel keeps its URL. For automatic recovery, use a [locally managed tunnel](#manage-the-tunnel-locally) and configure a supervisor such as macOS [launchd](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html) to restart the `share` command when it exits. Start `serve` separately so a tunnel restart leaves local agent turns running.

Both the saved tunnel and `share --tunnel-credentials` check the tunnel’s [local `/ready` endpoint](https://developers.cloudflare.com/api/tooling/tunnels/ready/) every three seconds. After 20 consecutive failed checks, the command stops the tunnel and exits. Each new start verifies the local server’s authentication challenge and access level before sharing. Agent Remote MCP does not install a supervisor.

### Private VPN

Use this for a client that makes its own HTTP requests over an existing encrypted VPN. `--vpn tailscale` looks up this computer's IPv4 address with [`tailscale ip -4`](https://tailscale.com/docs/reference/tailscale-cli). For [Nebula](https://nebula.defined.net/docs/config/tun/), WireGuard or another VPN, pass the actual interface address, for example `--vpn 192.168.100.23`. Connect to the printed URL with the API key.

The server accepts a private IPv4, shared CGNAT or IPv6 ULA address. It cannot tell a LAN address from a VPN address. Restrict access to trusted peers in the VPN or host firewall. VPN mode never starts a public tunnel.

## MCP tools

| Tool | Purpose |
| --- | --- |
| `list_projects` | Get allowed project names and Git availability. |
| `list_sessions` | Filter by project, agent or state. Set `previews` for a briefing. Check `can_send`, `can_interrupt` and `has_screen`. |
| `read_session` | Get recent replies. Request `include_screen` for a terminal view or pass a `message_id` returned by a send. Output marked `terminal` can include prompts. |
| `wait_for_session` | Wait for a reply or state change by exact session ID or launch ID. Pass an optional `message_id` and a `timeout_seconds` value from 1 to 50 (default 30). |
| `list_files`, `search_code`, `read_file`, `git_status` | Find tracked paths, search literal text, read current lines and inspect changes. |
| `spawn_agent` | Start `claude`, `codex` or `agy` in a project. Use the returned `launch_id` as the session ID. |
| `send_message` | Give one session a follow-up. Use the returned `message_id` with `wait_for_session` when available. |
| `interrupt_session` | Request cancellation of a running turn. Check its subsequent state. |
| `notify_when_done` | Request one [completion alert](#completion-notifications) by session ID or launch ID. Pass a `message_id` from `send_message` to follow a specific message. |

For example, ask “Wait up to 30 seconds for Claude Code to answer and tell me if it needs a decision.” One call returns the usual `read_session` details with `previous_state`, `changed` and `timed_out`. A matching direct reply returns immediately, even if it arrived before the call. Without a message ID, the wait starts from the current replies and state. A timeout leaves the session running.

If cmux or its inbox is unavailable, `wait_for_session` follows new replies and state changes while the session remains readable. Only `direct_replies` confirms an answer to the specific message. An unknown session or a message from a different sender still produces an error.

All eight inspection tools declare `readOnlyHint: true` and `destructiveHint: false`. The [client controls approval](https://support.claude.com/en/articles/11176164-use-connectors-to-extend-claude-s-capabilities). Keep confirmation enabled for sending, launching, interrupting and requesting alerts.

## Completion notifications

Ask “Let me know when the API review finishes.” The server checks every three seconds and sends one alert when it sees a working session become idle, need input or fail. A matching direct reply also triggers a message-specific alert. An idle session must start work first. Watches stop when the server exits.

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

| Other `type` values | Settings |
| --- | --- |
| `ntfy` | Set `server_url` and `topic` for [JSON publishing](https://docs.ntfy.sh/publish/#publish-as-json). Use a protected topic and set `token` for bearer authentication. |
| `webhook` | Set `url` and an optional bearer `token`. Receives JSON with `title` and `message`. |
| `command` | Set `argv = ["/absolute/path/to/notify", "{title}"]`. Arguments and `stdin` accept `{title}` and `{message}`. Standard input defaults to `"{message}"`. |

Use HTTPS for remote destinations. Commands run directly without a shell. Keep untrusted reply text on standard input and out of shell scripts and command lines.

## Access and privacy

The server generates a separate random 256-bit key per access level in `~/.config/agent-remote-mcp/` with file permissions `0600`. At startup it prints the command to retrieve the right key. For direct key authentication, configure the client to send exactly one header on every MCP request, either `X-API-Key` or `Authorization: Bearer <key>`. A request without valid credentials gets `401` before tool discovery.

| Server mode | Key command | Access |
| --- | --- | --- |
| Plain local `serve` | `agent-remote key` | Eleven tools plus configured notifications on loopback only |
| `--read-only`, including the remote default | `agent-remote key --read-only` | Eight inspection tools |
| `--allow-control` | `agent-remote key --allow-control` | Eleven tools plus configured notifications |

Anyone with the matching key and a route to the server can use its tools. Keys persist across restarts and apply to all servers at the same access level under your OS account. Use a personal connector and keep confirmation enabled for control tools. On macOS, append `| pbcopy` to keep secrets out of terminal history.

To revoke a key, add `--rotate` to the matching key command. For example, `agent-remote key --read-only --rotate | pbcopy` replaces the inspection key. Existing clients lose access on their next request. Update the connector with the new key. Rotation leaves in-progress work running.

The project list limits session selection, direct source reads and launch directories. Agents can change files or incur usage. Their CLI settings and [spawn flags](#flags-for-spawned-agents) determine what they can do without prompting. Interactive approvals stay in the terminal.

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

Inspired by [earlier work on voice control for Claude Code](https://github.com/jantomec). You start the conversation in your MCP client. The server has no microphone, transcription service or outbound calling.
