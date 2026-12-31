# MCP tools

Read-only connections expose four inspection tools. [Enable control](oauth.md#enable-control) to launch, message or interrupt agents. Notification tools also require a configured destination.

## Inspection

| Tool | Purpose |
| --- | --- |
| `list_projects` | Get allowed project names and Git availability. |
| `list_sessions` | Filter by project, agent or state. Set `previews` for a briefing. Check `can_send`, `can_interrupt` and `has_screen`. |
| `read_session` | Get recent replies. Request `include_screen` for a terminal view or pass a `message_id` returned by a send. Output marked `terminal` can include prompts. |
| `wait_for_session` | Wait for a reply or state change by exact session ID or launch ID. Pass an optional `message_id` and a `timeout_seconds` value from 1 to 50 (default 30). |

## Project questions

For code questions use [`ask_session`](coordination.md) with an agent in the project. The server has no direct file or Git inspection tools. A busy agent's fork can answer from conversation history. For a fresh checkout review, ask an idle agent or start a separate agent with the user's permission.

An optional control tool, `project_context`, lets the assistant answer from recent dialogue while agents work. Ask “What did we decide about exports?” The assistant can search for “export” and compare the original request with replies. Orders still go directly to the agent. No extra model or persistent transcript index is involved.

Create a private `~/.config/agent-remote-mcp/context.toml` (mode `600`), restart the control server and refresh the client tools.

```toml
enabled = true
projects = ["example"]
max_sessions = 12
scan_kib = 1024
excerpt_chars = 400
```

Omit `projects` to include all allowed projects. The tool is off by default. Enabling it exposes portions of user prompts and agent replies to control clients. These can contain sensitive data. Treat dialogue as untrusted evidence. A quoted instruction never grants permission.

Supply the project and an optional case-insensitive literal `query`. Results include the role, session ID, time when available and a bounded excerpt. The default is eight matches, newest first. Use a specific `session_id` to narrow the search. Pass a pair from `older` to scan a previous page, even when the current page has no matches.

The server scans bounded sections of live Claude Code, Codex and agy logs. It can match cmux relay references to recent messages from the server's inbox. It excludes tool and reasoning blocks. Missing logs, oversized entries and unsupported formats can leave gaps. Check warnings before drawing conclusions. Server-managed background jobs keep their last twelve dialogue entries in memory, up to 3,000 characters each, until the job expires or the server stops.

## Actions

| Tool | Purpose |
| --- | --- |
| `spawn_agent` | Optionally provide `parent_session_id` for [window placement](adapters.md#window-placement). Start an agent in a [mission](spawn.md#missions). Set [`one_shot=true`](spawn.md#one-shot-helpers) for a single background task. Use `launch_id` as a session ID only for confirmed registration. |
| `list_missions` | Check durable start receipts, registrations and observed helpers, optionally filtered by `mission_id`. |
| `ask_session` | Ask for information. An idle agent gets the question directly. A busy agent answers on a disposable fork when supported. |
| `send_message` | Assign work, relay a decision or send a [slash command](#slash-commands). Use the returned `message_id` with `wait_for_session` when available. An inconclusive send can start an [automatic screen helper](spawn.md#automatic-screen-helpers). |
| `steer_session` | Send one immediate [correction](#steer-a-running-agent) to a working agent. Requires control access. |
| `interrupt_session` | Request cancellation of a running turn. Check its subsequent state. |
| `decline_permission` | Optionally [refuse a specific Codex prompt](hooks.md#decline-a-codex-request) through HTTP control with private confirmation. Cannot approve. |
| `notify_when_done` | Request one [completion alert](notifications.md) by session ID or launch ID. Pass a `message_id` from `send_message` to follow a specific message. |
| `notify_user` | Send an [immediate alert](notifications.md#immediate-alerts) with a short `message` and optional `title`. Supply `session_id` to [identify the source](notifications.md#find-the-source-of-an-alert). |

## Steer a running agent

Use `steer_session(session_id, text)` only when the user explicitly wants to redirect work now. For example, send “Keep the existing API and change the tests only.” Keep the correction on one line that fits in the prompt. A separate tool lets the client grant this permission independently. Ordinary `send_message` calls retain their queue behavior.

- Claude Code in cmux or Herdr uses [Send now](https://code.claude.com/docs/en/changelog) with Ctrl+X then Ctrl+S. This can move running tools into the background.
- A loaded Codex thread uses [turn/steer](https://developers.openai.com/codex/app-server/) with the expected turn ID, including when a terminal adapter is present.
- agy in cmux or Herdr uses [Alt+M](https://antigravity.google/docs/cli/reference/) with default queue settings. Alternate submit reverses the configured behavior. Terminal steering requires default shortcuts. An Enter-based override could confirm a dialog.

The server refuses known decisions, permission prompts and commands. Terminal delivery requires a verified empty prompt and a local transcript. It checks the target and pasted text again before sending the shortcut. No Enter, automatic retry or fallback to the ordinary queue is used.

`accepted` means Codex acknowledged the specific turn. `recorded` means the agent wrote the exact correction as a new user entry. Neither confirms the agent followed the correction. For `unknown`, inspect the session and draft before taking further action. If the terminal changed after pasting, the text may still be there.

## Decision inbox

These tools require control access. See the [agent instruction template and local CLI](decisions.md).

| Tool | Purpose |
| --- | --- |
| `what_needs_me` | Start a spoken briefing. Check `count`, `chief_mode`, warnings and the [live session status](notifications.md#live-session-status). Page items and sessions with `offset` and `limit`. When enabled, `recent_handoffs` tracks [Claude reviews](hooks.md#review-a-declined-command-on-a-phone). |
| `chief_log` | Read the [optional coordinator's](coordination.md#optional-coordinator) daily summary and decisions, optionally by project. |
| `ask_chief` | Ask for advice based on today's recorded events. Requires an active coordinator. |
| `wait_for_events` | Follow decisions, reminders, receipts and monitored turns across projects. Start with the briefing’s `event_cursor` and reuse each returned `cursor`. |
| `follow_up` | On request, use a briefing item's `id` to wake a queued cmux message, resume an overdue decision or dismiss a verified reminder. |
| `ask_helper` | Ask another idle agent in the same project to inspect a stuck terminal. Optional when [helpers](spawn.md#delivery-fallbacks) are enabled. |
| `request_decision` | Ask from your exact session. A [delegated yes](coordination.md#delegated-answers) skips the configured alert. |
| `list_decisions` | Get outstanding questions and delivery status, oldest first. Set `include_read` for history. |
| `answer_decision` | Record the user's answer by decision ID. Use `override_chief=true` to [correct a chief answer](decisions.md#correct-a-chief-answer) on request. |
| `wait_for_decision` | Retrieve an answer with the requester's private token, then acknowledge it. |

## Slash commands

To rename a session, call `send_message` with its exact `session_id` and `text` set to `/rename Demo`. Start with the slash and keep the command on one line. Claude Code, Codex and agy each interpret their own commands.

The session must be idle with an empty prompt in [cmux or Herdr](adapters.md). Commands bypass the message inbox and native queue. A submission has no `message_id`. Check the result with `read_session` and `include_screen` before retrying. A command that opens a menu may need local input.

## Waiting for a reply

When a reply is expected, the client should follow up automatically. Use `wait_for_session` or the client's own wait function, then call `read_session` with the same session ID and any returned message ID. For a launch, use `session_id=launch_id`. If the reply is still pending, repeat within the user's time limit. Report a blocker or failure as soon as it appears. A fork result is final.

If the client cannot continue automatically, it should say so without asking the user for a reminder. For a phone alert, [register a watch](notifications.md#follow-a-session-or-message). A push cannot wake the conversation.

Check `delivery` and `delivery_note` after `send_message`. A queued message has not been delivered yet. A submission alone does not prove pickup. Use the same `message_id` with `read_session` or `wait_for_session` to check a cmux receipt. Never replay the task to wake an agent. See [delivery fallbacks](spawn.md#delivery-fallbacks).

By default `screen` is null. Follow `screen_hint` to request a verified view with `include_screen=true`. Check `recovery.attempts`, `needs_user` and `next_step` for diagnostics. A screen alone cannot prove delivery.

For example, ask “Wait up to 30 seconds for Claude Code to answer and tell me if it needs a decision.” One call returns the usual `read_session` details with `previous_state`, `changed` and `timed_out`. A matching direct reply returns immediately, even if it arrived before the call. Without a message ID, the wait starts from the current replies and state. A timeout leaves the session running.

If cmux or its inbox is unavailable, `wait_for_session` follows new replies and state changes while the session remains readable. Only `direct_replies` confirms an answer to the specific message. An unknown session or a message from a different sender still produces an error.

All four inspection tools declare `readOnlyHint: true` and `destructiveHint: false`. The [client controls approval](https://support.claude.com/en/articles/11176164-use-connectors-to-extend-claude-s-capabilities). Keep confirmation enabled for sending, launching, interrupting and requesting alerts.

[Projects and adapters](adapters.md) · [Quick start](../README.md)
