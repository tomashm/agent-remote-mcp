# Questions for an agent

Use `ask_session(session_id, question)` for information and `send_message(session_id, text)` for instructions. The tool you choose determines the intent. Punctuation and wording have no effect on routing.

| Example | What happens |
| --- | --- |
| Ask an idle agent “Where is the export format defined?” | `route: session` returns a delivery receipt. Use `wait_for_session` with the session ID and any message ID. Check `read_session` for a reply that already arrived. |
| Ask a busy builder “What would we lose by dropping CSV support?” | `route: fork` returns an answer from saved history or `unavailable`. Nothing goes into the builder's queue. |
| Assign “Could you remove CSV support?” | `send_message` uses the normal task delivery path, including queues where supported. |

For questions that require current code, ask an idle agent in the project to inspect it. If authorized, use `spawn_agent` for a separate review. A fork can only use what the conversation already contains.

## Busy and blocked sessions

When the session is working, blocked or unable to accept a question, the server tries a fork. An unconfirmed send stays on the original delivery path. Never submit a second copy to get a faster answer.

The server starts a disposable Claude Code or Codex process from the selected conversation's saved history. This works with native sessions, cmux and Herdr. An active turn may be only partly saved. The first turn of a managed job has to produce a conversation ID before a fork is possible. The CLI needs to support `--fork-session` or `codex exec fork`. Missing history, unsupported agents and timeouts return `unavailable`. The default fork timeout is 35 seconds, adjustable with `timeout_seconds` from 1 to 45.

Every fork result says `sent_to_builder: false`. The client keeps the decision. Only send it to the builder when explicitly asked. A failed fork never queues the question.

Forks use restricted CLI arguments independent of normal spawn settings. The chosen CLI can send conversation history and the question to its model provider. The server requests an ephemeral session and keeps no transcript of its own. Provider and client retention policies still apply. A matching prompt prefix may save input tokens. Tool and model differences can prevent reuse. When available, `cached_input_tokens` reports the CLI's count for the request.

## Optional coordinator

The coordinator is off by default. Control clients always have the same three tools for side questions and coordination. Refresh tools once after upgrading. Start a briefing with `what_needs_me` and check `chief_mode`.

| Mode | How to follow up |
| --- | --- |
| `off` | Follow sessions directly. Side questions still work. |
| `active` | Check `chief_today` for a digest. Ask `ask_chief` for advice or read `chief_log`. |
| `unavailable` | Check receipts and outstanding items directly before taking over. Check the private configuration, history and CLI sign-in. |

The coordinator records status changes, watches new work and flags blockers for review. Its only actions are local records and advice. It cannot send orders, answer decisions, sign in, pay, delete anything or grant local approvals. Treat model advice and event text as untrusted. A completed turn still needs verification.

To enable it, create `~/.config/agent-remote-mcp/chief.toml` outside your projects with permissions `600`. Restart the control server after changing the file.

```toml
enabled = true
agent = "claude"
model = "sonnet"
effort = "high"
include_replies = false
adaptive_cache = true
```

Choose `claude` or `codex`. Both `model` and `effort` are optional. Omit either to keep the isolated CLI's default for that setting. Use a model ID or alias that your CLI accepts. Choose a supported effort level from `low`, `medium`, `high`, `xhigh` or `max`. Codex also accepts `ultra` and `persistent` on compatible models. These settings apply to the coordinator's automatic briefings, answers and cache renewals. Builders and side questions keep their own settings.

Enabling the coordinator allows that CLI to send project names, session IDs and short event summaries from all configured projects to its model provider. Messages sent through the server trigger activity without copying the instruction. Set `include_replies = true` to also include up to 400 characters of the latest reply after a turn ends. Advice can reflect that content.

The local monitor detects turn endings, requests for input and overdue deliveries. A fast external turn can finish between observations. The worker groups new events by project and records each decision before requesting advice. Overlapping servers share the same event cursor. A failed request leaves the record intact and does not repeat the action. Routine local checks and delivery receipts use no model calls. Existing [notification settings](notifications.md) control pushes.

Ask “What needed review today?” The tool `chief_log(day, project, offset)` defaults to today in server local time and all configured projects. It returns totals, up to three recent highlights and 25 records per page, newest first. Each entry identifies the session, event, decision, reason and action. One batch's advice appears on its last entry. For another day use `YYYY-MM-DD`. The optional `ask_chief(question, project)` sends today's digest and latest 25 records to the chosen model on demand.

The private log shares `decisions.sqlite3` and the [attention history settings](notifications.md#find-the-source-of-an-alert). Retention defaults to seven days. Setting `retention_days = 0` disables coordination. With `include_summary = false`, the worker keeps only structured records and skips automatic model calls. Turning the coordinator off leaves unexpired records readable.

## Cache use

The coordinator lets an idle cache expire. Closely spaced events can reuse a warm cache on their own. For Claude, a reported five-minute cache and a measured cache hit allow one short renewal 4½ minutes after a real event. At least two gaps in the past half hour, including the latest, must be between 5 and 9½ minutes. Estimated savings must exceed twice the renewal cost. A missed renewal disables further attempts for that process.

The local estimates use configurable `read_weight = 0.1` and `write_weight = 1.25` relative to fresh input. These are planning assumptions. Subscription quota savings are unknown. Hour-long caches, unknown lifetimes and Codex skip renewal. Set `adaptive_cache = false` to rule out renewal calls.
