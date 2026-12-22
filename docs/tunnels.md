# Cloudflare tunnels

For a persistent address with OAuth, follow the [quick start](../README.md#quick-start-with-a-fixed-url). Keep the computer awake while the connector is in use.

## Saved tunnel

You can pass the hostname directly with `agent-remote setup mcp.example.com`. Run `agent-remote serve --online` from the project to share. Ctrl-C stops the server, its background turns and the tunnel.

- Repeating setup for the same hostname reuses the saved configuration. If DNS setup failed, retry with an unused name. Use `agent-remote setup --repair` to recreate a missing record. Setup never requests a DNS overwrite. Switching names leaves the previous DNS record in Cloudflare.
- Setup uses [cloudflared login](https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/create-local-tunnel/) in a temporary directory. Select the domain that owns the hostname. To use an existing account certificate for this domain, pass `--origin-cert ~/.cloudflared/cert.pem` to setup.
- Keep `~/.config/agent-remote-mcp/cloudflare/` private. It contains the hostname and `credentials.json` for running the tunnel. A login certificate created during setup is discarded. Back up the tunnel credentials outside your projects.
- Plain `serve`, VPN, stdio and standalone `share` ignore the saved tunnel. An explicit `--tunnel-token-file` overrides it. An incomplete setup stops `serve --online` before it publishes anything.

## Quick Tunnel

Before setup, `agent-remote serve --online` creates a [Quick Tunnel](https://developers.cloudflare.com/tunnel/get-started/quick-tunnels/) without a domain or Cloudflare account. The URL changes on every start. Use the [API key option in Claude](oauth.md#claude-with-an-api-key). For ChatGPT, set up a fixed URL with OAuth.

The server checks for an authentication challenge over HTTPS without sending your key. It closes the Quick Tunnel if verification fails.

## Share a running server

To share an existing `agent-remote serve --read-only` server, run `agent-remote share` in another terminal. For control, specify `--allow-control` on both commands. `share` refuses a plain local server or a permissions mismatch. Ctrl-C in the second terminal closes only the tunnel.

## Manage the tunnel locally

[Create a named tunnel with cloudflared](https://developers.cloudflare.com/tunnel/features/locally-managed-tunnels/create-local-tunnel/) and [route your hostname to it](https://developers.cloudflare.com/tunnel/concepts/routing/). Keep the generated credentials JSON outside your projects, readable only by your user. Replace the hostname and file path below.

Run these commands in separate terminals. For control, replace `--read-only` with `--allow-control` on both. If you change the port, pass the same `--port` to both.

```sh
agent-remote serve --oauth-hostname mcp.example.com --read-only
agent-remote share --hostname mcp.example.com --read-only \
  --tunnel-credentials ~/.cloudflared/YOUR-TUNNEL-ID.json
```

This enables [OAuth](oauth.md) and routes only the MCP, authorization and icon paths to the server. For API key access alone, omit `--oauth-hostname mcp.example.com` from the first command. Keep the tunnel credentials on your computer.

## Manage the tunnel in the Cloudflare dashboard

[Create a dedicated, remotely managed Cloudflare Tunnel](https://developers.cloudflare.com/tunnel/get-started/). Add a published application route for your hostname, for example `mcp.example.com`. Set the service to `http://127.0.0.1:8377` and [HTTP Host Header](https://developers.cloudflare.com/tunnel/reference/origin-parameters/#httphostheader) to `127.0.0.1:8377`. Change both ports if you use `--port`.

Save only the tunnel token in a private file outside your projects. Use [cloudflared 2025.4.0 or later](https://developers.cloudflare.com/tunnel/reference/run-parameters/#token-file).

```sh
chmod 600 ~/.config/agent-remote-mcp/cloudflare.token
agent-remote serve --online --tunnel-token-file ~/.config/agent-remote-mcp/cloudflare.token
```

Use your hostname with `/mcp` in Claude and choose [API key authentication](oauth.md#claude-with-an-api-key). Only `cloudflared` needs the tunnel token. The token-file command overrides any saved tunnel and does not automatically enable OAuth.

## Optional Cloudflare Access

If your client supports extra headers, you can protect the entire hostname with [Cloudflare Access](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/self-hosted-public-app/). Create a Service Auth policy restricted to one [service token](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/), enable Protect with Access on the tunnel and keep the MCP key. This requires separate configuration in Cloudflare. The client must send `CF-Access-Client-Id` and `CF-Access-Client-Secret` alongside `X-API-Key`. [Claude restricts custom header names](https://claude.com/docs/connectors/custom/add-unlisted#authenticate-with-request-headers). If Claude rejects them, configure [single-header authentication](https://developers.cloudflare.com/cloudflare-one/access-controls/service-credentials/service-tokens/#authenticate-with-a-single-header) in Access and use `X-Auth-Token` for the service token.

## Automatic recovery

Use a [locally managed tunnel](#manage-the-tunnel-locally) and configure a supervisor such as macOS [launchd](https://developer.apple.com/library/archive/documentation/MacOSX/Conceptual/BPSystemStartup/Chapters/CreatingLaunchdJobs.html) to restart `share` when it exits. Run `serve` separately so a tunnel restart leaves local agent turns running. See [reconnecting after sleep](troubleshooting.md#after-sleep).

Both the saved tunnel and `share --tunnel-credentials` check the tunnel’s [local `/ready` endpoint](https://developers.cloudflare.com/api/tooling/tunnels/ready/) every three seconds. After 20 consecutive failed checks, the command stops the tunnel and exits. Each new start verifies the local server’s authentication challenge and access level before sharing. Agent Remote MCP does not install a supervisor.

[Troubleshooting](troubleshooting.md) · [Quick start](../README.md)
