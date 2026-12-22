# Local clients

If the MCP client runs on the same computer, it can start Agent Remote MCP over stdio or connect to a local HTTP server. Both work without Cloudflare.

## Standard input and output

Add this entry to the client's MCP configuration. Replace the project path with your own. The client launches the process and communicates with it directly, so no key is required.

```json
{
  "mcpServers": {
    "agent-remote": {
      "command": "agent-remote",
      "args": ["stdio", "--project", "/absolute/path/to/repo", "--read-only"]
    }
  }
}
```

Remove `--read-only` to allow control. If the client has a limited `PATH`, use the full path from `command -v agent-remote` and make sure the agent CLIs are on its path.

## Local HTTP

Run `agent-remote serve --read-only` in your project and connect to `http://127.0.0.1:8377/mcp`. Use `agent-remote key --read-only` in a second terminal and configure the [authentication header](oauth.md#api-keys). Use `--port` to change the port.

Plain `agent-remote serve` enables control on loopback and uses a separate local key from `agent-remote key`. Ctrl-C stops the server and its background turns. Interactive terminals stay open.

[Projects and adapters](adapters.md) · [Quick start](../README.md)
