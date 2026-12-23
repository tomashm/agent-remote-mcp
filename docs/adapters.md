# Projects and terminal adapters

Run the server from a project you trust. For remote access, use the [fixed URL setup](../README.md#quick-start-with-a-fixed-url) first.

## Select projects

- `--project /path/to/repo` selects a directory. Repeat for more projects. Names must be unique. The default is the current directory.
- `--live` adds projects with active sessions under `~/projects` at startup. The server uses the nearest Git root or the exact directory outside Git. Hook reports alone never add a project.
- `--read-only` exposes eight inspection tools. This is the default for `--online` and `--vpn`. Session replies, code and terminal output can still contain secrets.
- `--allow-control` enables sending, interrupting and launching agents over HTTP with a separate key. Keep the project list small.

## Choose an adapter

| Option | Available sessions |
| --- | --- |
| Native (default) | Background turns, active Claude Code sessions, loaded local Codex threads and optional hook reports. |
| `--adapter cmux` | Native support plus [cmux](https://cmux.com/) terminals. |
| `--adapter herdr` | Native support plus [Herdr](https://herdr.dev/) agent panes. Start inside Herdr. |

Use one adapter at a time. Native support stays on. You can use the same project and adapter flags with `doctor` and `stdio`.

## Launch agents

This example [enables control](oauth.md#enable-control) in cmux for the current project.

```sh
agent-remote serve --online --allow-control --adapter cmux
```

With `--adapter cmux` or `--adapter herdr`, `spawn_agent` opens a new workspace in the selected project without moving focus. It waits for the agent to register on that terminal and returns the same ID as `list_sessions`. Use it to send a follow-up during a turn, read the screen, wait for replies or request a notification. Interactive sessions stay in the terminal when the server restarts.

The server uses background turns in native mode or when it cannot reach the selected adapter before launch. It keeps the last five replies in memory and uses the conversation ID for follow-ups between turns. Background handles last until the server stops.

| Agent | Background turns | Interactive sessions |
| --- | --- | --- |
| Claude Code | `claude -p` and `--resume` | [`claude agents --json`](https://code.claude.com/docs/en/agent-view) supplies status. Visible replies come from local transcripts. Use a terminal adapter to send or interrupt. |
| Codex | `codex exec --json` and `exec resume` | The [local app server](https://developers.openai.com/codex/app-server/) supplies loaded threads, replies and interrupts. Messages go through `codex queue`. Standalone terminals can report state through hooks or use an adapter. |
| agy | Native JSON streams and `--conversation` | Optional hooks report state and transcript paths. A terminal adapter can send or interrupt. |

Agent Remote MCP checks the live target before sending. Once it requests a workspace, it never resubmits the task automatically. Check `startup` for `workspace_created`, `agent_started` or `registered`. If `launch_id` is null, check `list_sessions` for the new workspace. A missing ID can mean that a hook is still starting.

`waiting_for` identifies recognizable prompts such as workspace trust or sign-in without returning the screen. Check `task_status` before continuing. When it is `not_submitted`, the new agent still needs its task after setup. If it is `unconfirmed`, check for activity before sending anything. [Troubleshoot missing sessions](troubleshooting.md#sessions-or-tools-are-missing).

## cmux

You can run `--adapter cmux` from a regular terminal or a launchd job. The server checks common CLI install locations and lets cmux discover its socket, respecting `CMUX_SOCKET_PATH` and your socket access settings. Run `agent-remote doctor --adapter cmux` in the same environment to check connectivity.

cmux queues the message once in the recipient's inbox. It can use `agent-msg` for Claude. The server checks the receipt against both surfaces and the message ID. If an idle foreground agent has not picked up the message, the server can paste a short wake-up. Before pressing Enter it rechecks the agent, prompt and queue. A draft, a dialog or an incomplete paste stops the wake-up. Delivery depends on [the receiving agent's hooks](hooks.md).

For Codex, the adapter checks the cursor and faint placeholder on the active terminal grid, even with Command Center open. It overrides a false draft warning only after a fresh check of the same agent, foreground process and empty field. An ordinary draft containing the placeholder words stays protected. If the agent picks up a message during paste or Enter leaves the pasted line behind, the adapter clears only its exact, unchanged text in the verified field. It leaves ambiguous or edited input alone. This applies to MCP deliveries. The standalone cmux CLI keeps its own draft check.

If cmux loses track of a restored agent, the server checks the foreground process before allowing screen reads and inbox messages. The agent may read a queued message on its next turn. Slash commands, wake-up keystrokes and terminal interrupts require live cmux tracking.

Sending [`/rename Demo`](tools.md#slash-commands) through MCP also renames the cmux tab. The server renames the workspace only if it created that workspace and the target is its only tab. It remembers workspace IDs in `~/.cache/agent-remote-mcp/cmux-workspaces/` across restarts.

Outside cmux, the first message to a cmux session opens an unfocused workspace named `Agent Remote MCP Inbox` for replies. The server saves only its workspace and surface IDs in `~/.cache/agent-remote-mcp/cmux-inbox` with permissions `600`. Reading or waiting never opens a workspace.

## Herdr

Herdr uses `agent start` in the new workspace and `agent prompt` for the task and follow-ups. On idle agents, it waits for activity after submission. An already working agent can finish an earlier task, so check the reply before assuming pickup. Herdr has no cmux inbox. Use the session ID alone to wait for a reply or request a notification.

[Spawn flags](spawn.md) · [MCP tools](tools.md) · [Troubleshooting](troubleshooting.md)
